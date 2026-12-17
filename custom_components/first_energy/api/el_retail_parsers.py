"""Pure functions mapping EL Retail payloads onto domain objects.

The shapes come from one customer's browser capture of the portal, so each
parser checks the structure it relies on and raises ParseError otherwise,
rather than guessing. Money arrives as JSON numbers here, not the decimal
strings of the original API. It goes through `str` into Decimal, which keeps
two-place amounts exact.
"""

from __future__ import annotations

import logging
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from ..domain import ElrAccount, ElrFinancials, ElrService, Invoice, MonthlyUsage
from .parsers import ParseError, _date, _decimal, _float, _object, _records

_LOGGER = logging.getLogger(__name__)


def _bool(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() == "true"
    return bool(value)


def _int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


# ------------------------------------------------------------------ login

def parse_login(payload: Any) -> str | None:
    """`POST /api/users/validate-user`: the bearer token, or None if refused."""
    if not isinstance(payload, dict) or not _bool(payload.get("isSuccess")):
        return None
    token = _object(payload.get("result")).get("token")
    return token if isinstance(token, str) and token else None


def login_messages(payload: Any) -> str:
    """The API's own explanation of a refused login, for the log."""
    if not isinstance(payload, dict) or not isinstance(payload.get("messages"), list):
        return ""
    return "; ".join(
        str(m.get("message")) for m in payload["messages"]
        if isinstance(m, dict) and m.get("message")
    )


# --------------------------------------------------------------- accounts

def parse_accounts(payload: Any) -> tuple[ElrAccount, ...]:
    """`GET /api/users/accounts`: every account the login can see."""
    out = []
    for raw in _records(payload, what="accounts"):
        services = []
        for prop in _records(raw.get("properties") or [], what="properties"):
            for svc in _records(prop.get("utilityServices") or [], what="utilityServices"):
                if svc.get("utilityAccountId") in (None, ""):
                    continue
                services.append(ElrService(
                    utility_account_id=str(svc["utilityAccountId"]),
                    nmi=str(svc.get("siteIdentifier") or ""),
                    product_type=str(svc.get("productTypeCode") or ""),
                    is_open=_bool(svc.get("isOpen")),
                ))
        if raw.get("accountNo") in (None, ""):
            raise ParseError("accounts: an account has no accountNo")
        out.append(ElrAccount(
            account_number=str(raw["accountNo"]),
            status=str(raw.get("status") or ""),
            is_open=_bool(raw.get("isOpen")),
            services=tuple(services),
        ))
    return tuple(out)


# -------------------------------------------------------------- financials

def parse_financials(payload: Any) -> ElrFinancials:
    """`GET /api/accounts/{account}/financials`."""
    if not isinstance(payload, dict):
        raise ParseError(f"financials: expected an object, got {type(payload).__name__}")
    if "totalBalance" not in payload:
        raise ParseError("financials: no totalBalance")
    return ElrFinancials(
        balance=_decimal(payload.get("totalBalance")),
        overdue_amount=_decimal(payload.get("overdueAmount")),
        overdue_invoices=_int(payload.get("noOfOverdueInvoices")),
        upcoming_invoices=_int(payload.get("noOfUpcomingInvoices")),
    )


# ------------------------------------------------------------- transactions

INVOICE_PREFIX = "invoice"


def parse_invoices(payload: Any) -> tuple[Invoice, ...]:
    """The bills in `GET /api/accounts/{account}/transactions`, newest first.

    The list mixes bills and payments. A bill is a debit described as
    "Invoice - 202612/1000003"; it is paid once its `amountDue` reaches zero
    or its status says so. Payments are left out.
    """
    out = []
    for raw in _records(payload, what="transactions"):
        description = str(raw.get("description") or "")
        if not description.lower().startswith(INVOICE_PREFIX):
            continue
        amount = _decimal(raw.get("debitAmount"))
        if amount is None:
            continue
        due = _decimal(raw.get("amountDue"))
        status = str(raw.get("status") or "")
        paid = status.upper() == "PAID" or (due is not None and due <= 0)
        number = description.split("-", 1)[1].strip() if "-" in description else ""
        out.append(Invoice(
            invoice_number=number,
            issue_date=_date(raw.get("date")),
            due_date=_date(raw.get("dueDate")),
            amount=amount,
            # Not reported on this platform.
            gst_amount=Decimal("0"),
            payment_status="PAID" if paid else (status.upper() or "UNPAID"),
            period_start=None,
            period_end=None,
        ))
    out.sort(key=lambda i: i.issue_date or date.min, reverse=True)
    return tuple(out)


# -------------------------------------------------------------------- usage

FEED_IN = "feed"


def _month(category: Any, year: int) -> date | None:
    """A chart category, "Jan 26" or just "Jan", as the first of that month."""
    text = str(category or "").strip()
    for fmt, with_year in (("%b %y", True), ("%b", False)):
        try:
            parsed = datetime.strptime(text, fmt)
        except ValueError:
            continue
        return date(parsed.year if with_year else year, parsed.month, 1)
    return None


def parse_usage_chart(payload: Any, year: int) -> tuple[MonthlyUsage, ...]:
    """`GET /api/utility/{id}/usage-chart?viewInterval=year&viewMode=USAGE`.

    One series per time-of-use band, plus one for feed-in, each holding a
    value per month. Months come back oldest first. The axis unit is checked,
    so a chart of dollars can never be read as kilowatt-hours.
    """
    if not isinstance(payload, dict):
        raise ParseError(f"usage chart: expected an object, got {type(payload).__name__}")
    axes = _records(payload.get("yAxis") or [], what="usage chart yAxis")
    units = {str(a.get("units") or "").strip().lower() for a in axes}
    if units != {"kwh"}:
        raise ParseError(f"usage chart: expected kWh, got units {sorted(units)}")

    bands: dict[date, dict[str, float]] = {}
    feed_in: dict[date, float] = {}
    for series in _records(payload.get("series") or [], what="usage chart series"):
        name = str(series.get("name") or "").strip()
        for point in _records(series.get("data") or [], what="usage chart data"):
            month = _month(point.get("category"), year)
            value = _float(point.get("value"))
            if month is None or value is None:
                _LOGGER.debug("Skipping usage point %r in series %r", point, name)
                continue
            if FEED_IN in name.lower():
                feed_in[month] = feed_in.get(month, 0.0) + value
            else:
                month_bands = bands.setdefault(month, {})
                month_bands[name] = month_bands.get(name, 0.0) + value

    months = sorted(set(bands) | set(feed_in))
    return tuple(
        MonthlyUsage(
            month=m,
            bands=tuple(bands.get(m, {}).items()),
            feed_in_kwh=feed_in.get(m),
        )
        for m in months
    )
