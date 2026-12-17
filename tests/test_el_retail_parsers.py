"""EL Retail parser tests, against fixtures in the captured shapes."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from conftest import load

from custom_components.first_energy.api.el_retail_parsers import (
    parse_accounts,
    parse_financials,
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
        months = parse_usage_chart(load("elr_usage_chart"), 2026)
        november = next(m for m in months if m.month == date(2026, 11, 1))
        assert [name for name, _ in november.bands] == ["Peak", "Shoulder", "Off Peak"]
        assert november.feed_in_kwh is not None and november.feed_in_kwh > 0
        assert november.consumption_kwh == pytest.approx(sum(k for _, k in november.bands))

    def test_unbilled_months_have_no_data(self):
        months = parse_usage_chart(load("elr_usage_chart"), 2026)
        assert [m.month.month for m in months if not m.has_data] == [12]

    def test_categories_without_a_year_take_the_requested_one(self):
        """The comparison chart labels months "Jan", without the year."""
        payload = load("elr_usage_chart")
        for series in payload["series"]:
            for point in series["data"]:
                point["category"] = point["category"].split()[0]
        months = parse_usage_chart(payload, 2025)
        assert months[0].month == date(2025, 1, 1)

    def test_a_chart_in_dollars_is_refused(self):
        payload = load("elr_usage_chart")
        payload["yAxis"][0]["units"] = "$"
        with pytest.raises(ParseError):
            parse_usage_chart(payload, 2026)
