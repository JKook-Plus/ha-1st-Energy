"""EL Retail client tests: login, the bearer token, and refusals.

The real client runs against a local HTTP server, so headers, retries and
parsing all execute. Only the far end is fake.
"""

from __future__ import annotations

import json
from datetime import date, timedelta
from decimal import Decimal

import aiohttp
import pytest
from conftest import load
from fake_api import jwt
from fake_el_retail_api import UNAUTHORIZED, FakeElrApi
from fake_el_retail_portal import Portal

from custom_components.first_energy.api.el_retail import BRAND_CODE, ElrClient
from custom_components.first_energy.api.exceptions import ApiError, AuthenticationError


@pytest.fixture
async def api(socket_enabled):
    fake = FakeElrApi()
    await fake.start()
    try:
        yield fake
    finally:
        await fake.stop()


@pytest.fixture
async def client(api):
    async with aiohttp.ClientSession() as session:
        yield ElrClient(session, "user@example.com", "hunter2", api_base=api.base_url)


class TestLogin:
    async def test_sends_the_credentials_and_brand(self, api, client):
        api.stub_login()
        await client.async_validate_credentials()

        (login,) = api.sent("login")
        assert json.loads(login.body) == {"userName": "user@example.com", "password": "hunter2"}
        assert login.headers["brand-code"] == BRAND_CODE
        assert "authorization" not in login.headers

    async def test_unknown_login_is_a_credential_failure(self, api, client):
        """The live API's answer to an unknown username, captured verbatim."""
        api.queue("login", status=401, body=UNAUTHORIZED)
        with pytest.raises(AuthenticationError):
            await client.async_validate_credentials()

    async def test_a_refusal_inside_a_success_status_is_a_credential_failure(
        self, api, client
    ):
        api.queue("login", payload={
            "result": None, "isSuccess": False,
            "messages": [{"messageType": "Error", "message": "Invalid password"}],
        })
        with pytest.raises(AuthenticationError):
            await client.async_validate_credentials()

    async def test_a_rejected_request_is_not_a_bad_password(self, api, client):
        """A 400 more likely means the login request's shape changed."""
        api.queue("login", status=400, body='{"title": "Bad Request"}')
        with pytest.raises(ApiError) as caught:
            await client.async_validate_credentials()
        assert not isinstance(caught.value, AuthenticationError)

    async def test_a_cloudflare_challenge_is_not_a_bad_password(self, api, client):
        """A block on the connection must not send the user to reset a working password."""
        api.queue("login", status=403, body="<html>Just a moment...</html>",
                  headers={"cf-mitigated": "challenge"})
        with pytest.raises(ApiError) as caught:
            await client.async_validate_credentials()
        assert not isinstance(caught.value, AuthenticationError)


class TestToken:
    async def test_is_sent_as_a_bearer_and_reused(self, api, client):
        api.stub_login("token-abc")
        api.queue("accounts", payload=load("elr_accounts"), always=True)
        api.queue("financials", payload=load("elr_financials"), always=True)

        await client.async_get_elr_accounts()
        await client.async_get_financials("9100001")

        assert len(api.sent("login")) == 1
        for request in (*api.sent("accounts"), *api.sent("financials")):
            assert request.headers["authorization"] == "Bearer token-abc"
            assert request.headers["brand-code"] == BRAND_CODE

    async def test_a_refused_token_gets_one_fresh_login(self, api, client):
        api.queue("login", payload=load("elr_login"))
        api.queue("login", payload={**load("elr_login"),
                                    "result": {"token": "second-token"}})
        api.queue("financials", status=401, body="")
        api.queue("financials", payload=load("elr_financials"))

        financials = await client.async_get_financials("9100001")

        assert financials.balance == Decimal("212.34")
        assert len(api.sent("login")) == 2
        assert api.sent("financials")[-1].headers["authorization"] == "Bearer second-token"

    async def test_refused_again_after_a_fresh_login_is_a_credential_failure(
        self, api, client
    ):
        api.stub_login()
        api.queue("financials", status=401, body="", always=True)
        with pytest.raises(AuthenticationError):
            await client.async_get_financials("9100001")
        assert len(api.sent("financials")) == 2

    async def test_an_expired_token_is_replaced_before_it_is_used(self, api, client):
        api.queue("login", payload={**load("elr_login"),
                                    "result": {"token": jwt(timedelta(minutes=-5))}})
        api.queue("login", payload={**load("elr_login"),
                                    "result": {"token": jwt(timedelta(hours=1), n=2)}})
        api.queue("financials", payload=load("elr_financials"), always=True)

        await client.async_get_financials("9100001")
        await client.async_get_financials("9100001")

        # The first token was already stale, so each call logged in; the
        # second token is fresh and is kept.
        assert len(api.sent("login")) == 2
        assert len(api.sent("financials")) == 2


class TestEndpoints:
    async def test_usage_chart_asks_for_the_year_view_of_electricity(self, api, client):
        portal = Portal()
        portal.fill(date(2026, 12, 1), date(2026, 12, 3))
        api.stub_login()
        for mode in ("USAGE", "COST"):
            api.queue("usage", payload=portal.year_chart(2026, mode))

        months = await client.async_get_monthly_usage("5500001", 2026)

        usage, cost = api.sent("usage")
        assert usage.path == cost.path == "/api/utility/5500001/usage-chart"
        assert usage.query == {
            "year": "2026", "productType": "POWER", "viewInterval": "year", "viewMode": "USAGE",
        }
        assert cost.query == {**usage.query, "viewMode": "COST"}
        assert len(months) == 12
        assert months[-1].cost_aud > 0

    async def test_a_month_is_asked_for_in_both_kwh_and_dollars(self, api, client):
        portal = Portal()
        portal.fill(date(2026, 12, 1), date(2026, 12, 3))
        api.stub_login()
        for mode in ("USAGE", "COST"):
            api.queue("usage", payload=portal.month_chart(date(2026, 12, 1), mode))

        days = await client.async_get_daily_totals("5500001", date(2026, 12, 3))

        usage, cost = api.sent("usage")
        assert usage.query == {
            "year": "2026", "month": "12", "productType": "POWER",
            "viewInterval": "month", "viewMode": "USAGE",
        }
        assert cost.query == {**usage.query, "viewMode": "COST"}
        assert [d.day.day for d in days if d.has_data] == [1, 2, 3]

    async def test_a_day_is_asked_for_in_both_kwh_and_dollars(self, api, client):
        day = date(2026, 12, 3)
        portal = Portal()
        portal.fill(day, day)
        api.stub_login()
        for mode in ("USAGE", "COST"):
            api.queue("usage", payload=portal.day_chart(day, mode))

        intervals = await client.async_get_interval_day("5500001", day)

        usage, cost = api.sent("usage")
        # No leading zeros, as the portal's own pages send it.
        assert usage.query == {
            "year": "2026", "month": "12", "day": "3", "productType": "POWER",
            "viewInterval": "day", "viewMode": "USAGE",
        }
        assert cost.query == {**usage.query, "viewMode": "COST"}
        assert intervals.consumption_kwh == pytest.approx(portal.consumption(day, day))

    async def test_transactions_are_read_as_invoices(self, api, client):
        api.stub_login()
        api.queue("transactions", payload=load("elr_transactions"))

        invoices = await client.async_get_invoices("9100001")

        (request,) = api.sent("transactions")
        assert request.path == "/api/accounts/9100001/transactions"
        assert [i.invoice_number for i in invoices] == ["202612/1000003", "202611/1000002"]

    async def test_an_error_status_is_an_api_error(self, api, client):
        api.stub_login()
        api.queue("financials", status=500, body="boom")
        with pytest.raises(ApiError) as caught:
            await client.async_get_financials("9100001")
        assert caught.value.status == 500
        assert not isinstance(caught.value, AuthenticationError)

    async def test_accounts_are_offered_to_the_config_flow(self, api, client):
        api.stub_login()
        api.queue("accounts", payload=load("elr_accounts"))

        (account,) = await client.async_get_accounts()

        assert account.account_id == "9100001"
        # Only the electricity service; the gas one has nothing to poll.
        assert account.service_point_ids == ("5500001",)
        assert account.is_open
