"""Pure functions mapping EL Retail payloads onto domain objects.

The shapes come from one customer's browser capture of the portal, so each
parser checks the structure it relies on and raises ParseError otherwise,
rather than guessing. Money arrives as JSON numbers here, not the decimal
strings of the original API. It goes through `str` into Decimal, which keeps
two-place amounts exact.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from ..domain import (
    DayTotals,
    ElrAccount,
    ElrFinancials,
    ElrService,
    IntervalDay,
    Intervals,
    Invoice,
    MonthlyUsage,
)
from .parsers import ParseError, _date, _decimal, _float, _object, _records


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
#
# The portal draws every view of usage as one chart: a series per time-of-use
# band plus one for feed-in, each a list of {category, value} points. The
# category is a month ("Jan 26"), a day ("Tu 1") or a time ("0:05").

KWH = "kwh"
DOLLARS = "$"

FEED_IN = "feed"

_SUBTITLE_DATE = re.compile(r"(\d{2})/(\d{2})/(\d{4})")


def _chart[T](
    payload: Any, unit: str, read_category: Callable[[str], T | None]
) -> tuple[dict[str, list[tuple[T, float]]], list[tuple[T, float]]]:
    """A chart's points, as (consumption by band, feed-in).

    The axis unit is checked, so a chart of dollars can never be read as
    kilowatt-hours. A chart with no points has nothing to mistake, and is
    simply empty. So is no chart at all, which the API answers with a 204.

    A category that can't be read is an error, not a point to skip: the
    total would be short, with nothing to show for it.
    """
    if payload is None:
        return {}, []
    if not isinstance(payload, dict):
        raise ParseError(f"usage chart: expected an object, got {type(payload).__name__}")

    bands: dict[str, list[tuple[T, float]]] = {}
    feed_in: list[tuple[T, float]] = []
    points = 0
    for series in _records(payload.get("series") or [], what="usage chart series"):
        name = str(series.get("name") or "").strip()
        target = feed_in if FEED_IN in name.lower() else bands.setdefault(name, [])
        for point in _records(series.get("data") or [], what="usage chart data"):
            value = _float(point.get("value"))
            if value is None:
                continue
            category = read_category(str(point.get("category") or "").strip())
            if category is None:
                raise ParseError(
                    f"usage chart: can't read category {point.get('category')!r}")
            target.append((category, value))
            points += 1

    if points:
        axes = _records(payload.get("yAxis") or [], what="usage chart yAxis")
        units = {str(a.get("units") or "").strip().lower() for a in axes}
        if units != {unit}:
            raise ParseError(f"usage chart: expected {unit}, got units {sorted(units)}")
    return bands, feed_in


def _chart_start(payload: Any) -> date | None:
    """The first date in the subtitle: "For 15/12/2026", "From 01/12/2026 to ..."."""
    found = _SUBTITLE_DATE.search(str(_object(payload).get("subTitle") or ""))
    if not found:
        return None
    day, month, year = map(int, found.groups())
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _check_period(payload: Any, expected: date, fmt: str) -> None:
    """Refuse a chart of another period than `expected`, compared as `fmt` writes it.

    Its points carry only a day or a time, so an API that answered with
    some other month or day would otherwise be filed under this one.
    """
    start = _chart_start(payload)
    if start is not None and start.strftime(fmt) != expected.strftime(fmt):
        raise ParseError(f"usage chart: asked for {expected}, got {start}")


def _total[T](bands: dict[str, list[tuple[T, float]]]) -> dict[T, float]:
    """The bands added together."""
    out: dict[T, float] = {}
    for points in bands.values():
        for key, value in points:
            out[key] = out.get(key, 0.0) + value
    return out


def _month(text: str, year: int) -> date | None:
    """"Jan 26" or just "Jan", as the first of that month."""
    for fmt, value in (("%d %b %y", f"1 {text}"), ("%d %b %Y", f"1 {text} {year}")):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            continue
    return None


def _clock_minute(text: str) -> int | None:
    """"16:05" as minutes after midnight."""
    found = re.fullmatch(r"(\d{1,2}):(\d{2})", text)
    if not found:
        return None
    hour, minute = map(int, found.groups())
    return hour * 60 + minute if hour < 24 and minute < 60 else None


def parse_usage_chart(usage: Any, cost: Any, year: int) -> tuple[MonthlyUsage, ...]:
    """The year view in kWh and in dollars: usage by month, oldest first.

    Empty if the chart is of another year, which is what asking for a year
    before the account existed may return.
    """
    for payload in (usage, cost):
        start = _chart_start(payload)
        if start is not None and start.year != year:
            return ()
    bands, feed_in = _chart(usage, KWH, lambda text: _month(text, year))
    priced, _ = _chart(cost, DOLLARS, lambda text: _month(text, year))

    by_month: dict[date, dict[str, float]] = {}
    for name, points in bands.items():
        for month, kwh in points:
            split = by_month.setdefault(month, {})
            split[name] = split.get(name, 0.0) + kwh
    exported = _total({FEED_IN: feed_in})
    charge = _total(priced)

    return tuple(
        MonthlyUsage(
            month=m,
            bands=tuple(by_month.get(m, {}).items()),
            feed_in_kwh=exported.get(m),
            cost_aud=charge.get(m, 0.0),
        )
        for m in sorted(set(by_month) | set(exported)) if m.year == year
    )


def parse_daily_totals(usage: Any, cost: Any, month: date) -> tuple[DayTotals, ...]:
    """The month view in kWh and in dollars: a total for each day, oldest first."""

    def day(text: str) -> date | None:
        """"Tu 1": the weekday is dropped, the number is the day."""
        found = re.search(r"(\d{1,2})$", text)
        try:
            return month.replace(day=int(found.group(1))) if found else None
        except ValueError:
            return None

    for payload in (usage, cost):
        # Not the day: the subtitle stops at today in the current month, so
        # it may well start late in the month an account was opened.
        _check_period(payload, month, "%Y-%m")
    used, exported = _chart(usage, KWH, day)
    priced, _ = _chart(cost, DOLLARS, day)

    consumption = _total(used)
    feed_in = _total({FEED_IN: exported})
    charge = _total(priced)
    return tuple(
        DayTotals(
            day=d,
            consumption_kwh=consumption.get(d, 0.0),
            feed_in_kwh=feed_in.get(d, 0.0),
            cost_aud=charge.get(d, 0.0),
        )
        for d in sorted(set(consumption) | set(feed_in))
    )


def parse_interval_day(usage: Any, cost: Any, day: date) -> IntervalDay:
    """The day view in kWh and in dollars, at the meter's own resolution.

    Feed-in is priced as a negative charge, and becomes a positive credit.
    """
    for payload in (usage, cost):
        _check_period(payload, day, "%Y-%m-%d")
    used, exported = _chart(usage, KWH, _clock_minute)
    priced, credited = _chart(cost, DOLLARS, _clock_minute)

    def intervals(bands: dict[str, list[tuple[int, float]]]) -> dict[str, Intervals]:
        return {name: tuple(points) for name, points in bands.items() if points}

    return IntervalDay(
        day=day,
        energy=intervals(used),
        cost=intervals(priced),
        feed_in=tuple(exported),
        feed_in_credit=tuple((minute, -aud) for minute, aud in credited),
    )
