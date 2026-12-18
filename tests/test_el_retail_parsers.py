"""EL Retail parser tests, against fixtures in the captured shapes."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from conftest import load
from fake_el_retail_portal import FEED_IN, Portal

from custom_components.first_energy.api.el_retail_parsers import (
    parse_accounts,
    parse_daily_totals,
    parse_financials,
    parse_interval_day,
    parse_invoices,
    parse_login,
    parse_usage_chart,
)
from custom_components.first_energy.api.parsers import ParseError


class TestLogin:
    def test_returns_the_token(self):
        assert parse_login(load("elr_login")) == "elr-token-1"

    @pytest.mark.parametrize("payload", [
        {"isSuccess": False, "result": {"token": "t"}},
        {"isSuccess": True, "result": {}},
        {"isSuccess": True, "result": None},
        [],
    ])
    def test_anything_short_of_a_successful_token_is_none(self, payload):
        assert parse_login(payload) is None


class TestAccounts:
    def test_reads_the_account_and_its_services(self):
        (account,) = parse_accounts(load("elr_accounts"))
        assert account.account_number == "9100001"
        assert account.is_open
        assert [s.product_type for s in account.services] == ["POWER", "GAS"]

    def test_electricity_leaves_out_gas(self):
        (account,) = parse_accounts(load("elr_accounts"))
        (power,) = account.electricity
        assert power.utility_account_id == "5500001"
        assert power.nmi == "4000000001"

    def test_an_account_without_a_number_is_rejected(self):
        payload = load("elr_accounts")
        del payload[0]["accountNo"]
        with pytest.raises(ParseError):
            parse_accounts(payload)

    def test_a_non_list_is_rejected(self):
        with pytest.raises(ParseError):
            parse_accounts({"accounts": []})


class TestFinancials:
    def test_money_is_exact(self):
        financials = parse_financials(load("elr_financials"))
        assert financials.balance == Decimal("212.34")
        assert financials.overdue_amount == Decimal("0.0")
        assert financials.upcoming_invoices == 1

    def test_a_payload_without_a_balance_is_rejected(self):
        with pytest.raises(ParseError):
            parse_financials({"overdueAmount": 0})


class TestInvoices:
    def test_payments_are_left_out(self):
        invoices = parse_invoices(load("elr_transactions"))
        assert [i.invoice_number for i in invoices] == ["202612/1000003", "202611/1000002"]

    def test_paid_and_unpaid(self):
        unpaid, paid = parse_invoices(load("elr_transactions"))
        assert not unpaid.is_paid
        assert unpaid.amount == Decimal("212.34")
        assert unpaid.issue_date == date(2026, 12, 10)
        assert unpaid.due_date == date(2026, 12, 24)
        assert paid.is_paid

    def test_nothing_left_to_pay_counts_as_paid_without_a_status(self):
        rows = load("elr_transactions")
        rows[0]["amountDue"] = 0.0
        assert parse_invoices(rows)[0].is_paid


class TestUsageChart:
    def test_bands_and_feed_in_are_kept_apart(self):
        months = parse_usage_chart(load("elr_usage_chart"), None, 2026)
        november = next(m for m in months if m.month == date(2026, 11, 1))
        assert [name for name, _ in november.bands] == ["Peak", "Shoulder", "Off Peak"]
        assert november.feed_in_kwh is not None and november.feed_in_kwh > 0
        assert november.consumption_kwh == pytest.approx(sum(k for _, k in november.bands))

    def test_each_month_has_its_cost_without_the_feed_in_credit(self):
        portal = Portal()
        portal.fill(date(2026, 10, 30), date(2026, 11, 2))
        months = parse_usage_chart(
            portal.year_chart(2026, "USAGE"), portal.year_chart(2026, "COST"), 2026)
        assert {m.month.month: m.cost_aud for m in months if m.has_data} == {
            10: pytest.approx(portal.cost(date(2026, 10, 1), date(2026, 10, 31)), abs=0.002),
            11: pytest.approx(portal.cost(date(2026, 11, 1), date(2026, 11, 30)), abs=0.002),
        }

    def test_months_without_readings_have_no_data(self):
        months = parse_usage_chart(load("elr_usage_chart"), None, 2026)
        assert [m.month.month for m in months if not m.has_data] == [12]

    def test_categories_without_a_year_take_the_requested_one(self):
        """The comparison chart labels months "Jan", without the year."""
        payload = load("elr_usage_chart")
        for series in payload["series"]:
            for point in series["data"]:
                point["category"] = point["category"].split()[0]
        months = parse_usage_chart(payload, None, 2026)
        assert months[0].month == date(2026, 1, 1)

    def test_a_chart_of_another_year_is_no_data(self):
        """What asking for a year before the account existed might return."""
        payload = load("elr_usage_chart")
        assert parse_usage_chart(payload, None, 2025) == ()
        payload["subTitle"] = None
        assert parse_usage_chart(payload, None, 2025) == ()

    @pytest.mark.parametrize("payload", [None, {}, {"series": [], "yAxis": []}])
    def test_no_chart_is_no_data(self, payload):
        assert parse_usage_chart(payload, None, 2026) == ()

    def test_a_chart_in_dollars_is_refused(self):
        payload = load("elr_usage_chart")
        payload["yAxis"][0]["units"] = "$"
        with pytest.raises(ParseError):
            parse_usage_chart(payload, None, 2026)


DAY = date(2026, 12, 3)
MONTH = date(2026, 12, 1)


@pytest.fixture
def portal() -> Portal:
    portal = Portal()
    portal.fill(MONTH, date(2026, 12, 16))
    return portal


class TestDailyTotals:
    def test_reads_usage_feed_in_and_cost(self, portal):
        days = parse_daily_totals(
            portal.month_chart(MONTH, "USAGE"), portal.month_chart(MONTH, "COST"), MONTH)
        assert [d.day.day for d in days] == list(range(1, 32))
        third = days[2]
        assert third.day == DAY
        assert third.consumption_kwh == pytest.approx(portal.consumption(DAY, DAY))
        assert third.feed_in_kwh == pytest.approx(portal.day_total(DAY, FEED_IN, "USAGE"))
        # The credit for feed-in, a negative charge, isn't in it.
        assert third.cost_aud == pytest.approx(portal.cost(DAY, DAY), abs=1e-3)

    def test_days_without_readings_have_no_data(self, portal):
        days = parse_daily_totals(
            portal.month_chart(MONTH, "USAGE"), portal.month_chart(MONTH, "COST"), MONTH)
        assert [d.day.day for d in days if d.has_data] == list(range(1, 17))

    def test_a_chart_of_another_month_is_refused(self, portal):
        with pytest.raises(ParseError, match="asked for 2026-11-01"):
            parse_daily_totals(
                portal.month_chart(MONTH, "USAGE"), portal.month_chart(MONTH, "COST"),
                date(2026, 11, 1))

    def test_a_month_that_starts_on_the_day_the_account_opened(self, portal):
        portal.opened = date(2026, 12, 9)
        days = parse_daily_totals(
            portal.month_chart(MONTH, "USAGE"), portal.month_chart(MONTH, "COST"), MONTH)
        assert len(days) == 31

    def test_the_two_charts_cannot_be_swapped(self, portal):
        with pytest.raises(ParseError, match="expected kwh"):
            parse_daily_totals(
                portal.month_chart(MONTH, "COST"), portal.month_chart(MONTH, "USAGE"), MONTH)


class TestIntervalDay:
    def parse(self, portal: Portal, day: date = DAY):
        return parse_interval_day(
            portal.day_chart(DAY, "USAGE"), portal.day_chart(DAY, "COST"), day)

    def test_intervals_are_keyed_by_clock_time(self, portal):
        day = self.parse(portal)
        assert day.consumption_kwh == pytest.approx(portal.consumption(DAY, DAY))
        assert day.energy["Peak"][-1] == (20 * 60 + 55, 0.1)
        assert len(day.feed_in) == 288

    def test_the_feed_in_credit_is_positive_and_priced_by_the_hour(self, portal):
        credit = dict(self.parse(portal).feed_in_credit)
        assert credit[9 * 60] == pytest.approx(0.05 * 0.035, abs=1e-4)
        assert credit[16 * 60] == pytest.approx(0.05 * 0.1, abs=1e-4)

    def test_a_chart_of_another_day_is_refused(self, portal):
        with pytest.raises(ParseError):
            self.parse(portal, date(2026, 12, 4))

    def test_an_unreadable_time_is_refused_not_dropped(self, portal):
        portal.unreadable_days.add(DAY)
        with pytest.raises(ParseError, match="half past one"):
            self.parse(portal)
