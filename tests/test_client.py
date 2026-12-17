"""Client tests: token lifecycle, 401 disambiguation, window arithmetic.

Every test runs the real client against a real (local) HTTP server, so header
construction, retry logic and parsing all execute for real. Only the far end is
fake.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from itertools import pairwise

import aiohttp
import pytest
from conftest import load
from fake_api import APP_HEADERS, EDGE_HEADERS, UNAUTHORIZED, FakeApi, jwt, unreachable_url

from custom_components.first_energy.api.auth import decode_jwt_expiry
from custom_components.first_energy.api.client import FirstEnergyClient
from custom_components.first_energy.api.exceptions import (
    ApiError,
    AuthenticationError,
    FirstEnergyError,
)

EMPTY_USAGE = {"data": {"reads": []}, "meta": {"totalRecords": 0}}


@pytest.fixture
async def api(socket_enabled):
    """`socket_enabled` comes from pytest-homeassistant-custom-component.

    That plugin blocks all sockets by default, loopback included, to stop tests
    reaching the real internet. These tests deliberately run a local server, so
    they opt back in explicitly.
    """
    fake = FakeApi()
    fake.base_url = await fake.start()
    try:
        yield fake
    finally:
        await fake.stop()


@pytest.fixture
async def client(api):
    async with aiohttp.ClientSession() as session:
        yield FirstEnergyClient(
            session, "user@example.com", "hunter2",
            api_base=api.base_url, portal_base=api.base_url, backfill_delay=0,
        )


class TestJwtDecoding:
    def test_reads_the_expiry_claim(self):
        assert decode_jwt_expiry(jwt(timedelta(hours=2))) > datetime.now(UTC)

    @pytest.mark.parametrize("bad", ["", "not-a-jwt", "a.b", "a.!!!!.c", "a.eyJ9.c"])
    def test_malformed_tokens_return_none_rather_than_raising(self, bad):
        """The caller then falls back to a conservative fixed lifetime."""
        assert decode_jwt_expiry(bad) is None


class TestAuthentication:
    async def test_sends_both_credential_headers(self, api, client):
        api.stub_auth()
        api.queue("accounts", payload=load("accounts_electricity"))
        await client.async_get_accounts()

        sent = api.for_endpoint("/v1/energy/accounts")[0].headers
        assert sent["authorization"].startswith("Bearer ")
        assert sent["adaptor-authorization"]
        # The adaptor header takes a bare token; a Bearer prefix is rejected.
        assert not sent["adaptor-authorization"].lower().startswith("bearer")

    async def test_bff_token_is_fetched_without_credentials(self, api, client):
        api.stub_auth()
        api.queue("accounts", payload=load("accounts_electricity"))
        await client.async_get_accounts()

        bff = api.for_endpoint("/api/GetBffToken")[0]
        assert "hunter2" not in bff.body
        assert bff.body in ("{}", "")

    async def test_wrong_password_is_reported_as_an_auth_failure(self, api, client):
        api.queue("bff", body=f'"{jwt()}"', always=True)
        api.queue("login", status=401, body=UNAUTHORIZED, headers=APP_HEADERS)
        with pytest.raises(AuthenticationError):
            await client.async_validate_credentials()

    async def test_edge_refusal_at_login_is_not_blamed_on_the_password(self, api, client):
        """Identical status and body — only the missing x-powered-by separates them.

        Reporting this as a bad password would send the user off to re-enter
        credentials that were never wrong.
        """
        api.queue("bff", body=f'"{jwt()}"', always=True)
        api.queue("login", status=401, body=UNAUTHORIZED, headers=EDGE_HEADERS)
        with pytest.raises(ApiError) as excinfo:
            await client.async_validate_credentials()
        assert not isinstance(excinfo.value, AuthenticationError)
        assert excinfo.value.refused_at_edge

    async def test_password_is_not_resent_on_every_request(self, api, client):
        api.stub_auth()
        api.queue("accounts", payload=load("accounts_electricity"), always=True)
        await client.async_get_accounts()
        await client.async_get_accounts()
        assert api.count("login") == 1

    async def test_expired_bff_token_refreshes_without_a_new_login(self, api, client):
        """The BFF token dies hourly; the access token lasts a day.

        Re-logging in on every BFF expiry would send the password to the server
        twenty-four times more often than necessary.
        """
        api.stub_auth(bff_ttl=timedelta(seconds=1))
        api.queue("accounts", payload=load("accounts_electricity"), always=True)
        await client.async_get_accounts()
        await client.async_get_accounts()
        assert api.count("bff") == 2
        assert api.count("login") == 1


class TestUnauthorizedRetry:
    async def test_a_single_401_is_retried_silently(self, api, client):
        """Routine case: the hourly BFF token aged out mid-poll."""
        api.stub_auth()
        api.queue("accounts", status=401, body=UNAUTHORIZED, headers=EDGE_HEADERS)
        api.queue("accounts", payload=load("accounts_electricity"))
        assert len(await client.async_get_accounts()) == 1

    async def test_edge_401_does_not_discard_the_access_token(self, api, client):
        """Only the BFF token is suspect, so the password stays unused."""
        api.stub_auth()
        api.queue("accounts", status=401, body=UNAUTHORIZED, headers=EDGE_HEADERS)
        api.queue("accounts", payload=load("accounts_electricity"))
        await client.async_get_accounts()
        assert api.count("login") == 1

    async def test_application_401_forces_a_full_reauthentication(self, api, client):
        """Here the access token itself may have expired, so re-login."""
        api.stub_auth()
        api.queue("accounts", status=401, body=UNAUTHORIZED, headers=APP_HEADERS)
        api.queue("accounts", payload=load("accounts_electricity"))
        await client.async_get_accounts()
        assert api.count("login") == 2

    async def test_a_second_401_surfaces_as_an_auth_failure(self, api, client):
        """Freshly minted tokens still rejected — now it is worth asking the user."""
        api.stub_auth()
        api.queue("accounts", status=401, body=UNAUTHORIZED, headers=APP_HEADERS, always=True)
        with pytest.raises(AuthenticationError):
            await client.async_get_accounts()

    async def test_server_errors_are_not_mistaken_for_auth_problems(self, api, client):
        api.stub_auth()
        api.queue("accounts", status=503, body="upstream unavailable")
        with pytest.raises(ApiError) as excinfo:
            await client.async_get_accounts()
        assert excinfo.value.status == 503
        assert not isinstance(excinfo.value, AuthenticationError)


class TestNetworkErrors:
    """Everything the client raises is a FirstEnergyError, signing in included.

    Signing in reaches the portal as well as the API. Its connection errors
    used to escape as aiohttp's own, as on 16/12/2026, when the portal
    served the wrong certificate.
    """

    @pytest.fixture
    async def unreachable_portal(self, api):
        async with aiohttp.ClientSession() as session:
            yield FirstEnergyClient(
                session, "user@example.com", "hunter2",
                api_base=api.base_url, portal_base=unreachable_url(),
            )

    async def test_a_request_that_cannot_sign_in(self, api, unreachable_portal):
        with pytest.raises(FirstEnergyError, match="sign-in failed"):
            await unreachable_portal.async_get_accounts()
        assert api.count("accounts") == 0

    async def test_checking_the_password_when_it_cannot_sign_in(self, unreachable_portal):
        with pytest.raises(FirstEnergyError, match="sign-in failed"):
            await unreachable_portal.async_validate_credentials()


class TestEndpoints:
    async def test_balance_and_invoices(self, api, client):
        api.stub_auth()
        api.queue("balance", payload=load("account_balance"))
        api.queue("invoices", payload=load("account_invoices"))
        assert await client.async_get_balance("638594")
        invoices = await client.async_get_invoices("638594")
        assert invoices[0].invoice_number

    async def test_service_point(self, api, client):
        api.stub_auth()
        api.queue("servicepoint", payload=load("servicepoint"))
        sp = await client.async_get_service_point("663701")
        assert sp.jurisdiction_code == "NSW"
        assert sp.timezone_name == "Australia/Sydney"


class TestUsageWindows:
    async def test_single_day_request_is_widened_then_filtered(self, api, client):
        """Equal dates return 400 DATE1_BEFORE_DATE2, so ask for two and trim."""
        api.stub_auth()
        api.queue("usage", payload=load("usage_recent_7d"))
        days = await client.async_get_usage("663701", date(2026, 8, 13), date(2026, 8, 13))

        query = api.for_endpoint("/usage")[0].query
        assert query["oldest-date"] == "2026-08-12"
        assert query["newest-date"] == "2026-08-13"
        assert [d.read_date for d in days] == [date(2026, 8, 13)]

    async def test_requests_five_minute_intervals_by_default(self, api, client):
        api.stub_auth()
        api.queue("usage", payload=load("usage_recent_7d"))
        await client.async_get_usage("663701", date(2026, 8, 6), date(2026, 8, 13))
        assert api.for_endpoint("/usage")[0].query["interval-reads"] == "MIN_30"

    async def test_every_page_is_fetched(self, api, client):
        """Three registers a day overflowed a page sized by days, losing days."""
        reads = load("usage_recent_7d")["data"]["reads"]
        api.stub_auth()
        api.queue("usage", payload={"data": {"reads": reads[3:]},
                                    "meta": {"totalRecords": len(reads), "totalPages": 2}})
        api.queue("usage", payload={"data": {"reads": reads[:3]},
                                    "meta": {"totalRecords": len(reads), "totalPages": 2}})
        days = await client.async_get_usage("663701", date(2026, 8, 6), date(2026, 8, 13))

        assert [r.query["page"] for r in api.for_endpoint("/usage")] == ["1", "2"]
        assert len(days) == len(reads)
        assert [d.read_date for d in days] == sorted(d.read_date for d in days)

    async def test_page_size_is_not_tied_to_the_number_of_days(self, api, client):
        api.stub_auth()
        api.queue("usage", payload=load("usage_recent_7d"))
        await client.async_get_usage("663701", date(2026, 8, 6), date(2026, 8, 13))
        assert int(api.for_endpoint("/usage")[0].query["page-size"]) >= 100

    async def test_reversed_dates_are_tolerated(self, api, client):
        api.stub_auth()
        api.queue("usage", payload=load("usage_recent_7d"))
        assert await client.async_get_usage("663701", date(2026, 8, 13), date(2026, 8, 6))

    async def collect(self, client, oldest, newest, **kwargs):
        return [
            (start, end, days)
            async for start, end, days in client.async_iter_usage_range(
                "663701", oldest, newest, chunk_days=30, **kwargs
            )
        ]

    async def test_range_walks_oldest_first(self, api, client):
        """So each chunk continues the running total of the one before it."""
        api.stub_auth()
        api.queue("usage", payload=load("usage_30d"), always=True)
        windows = await self.collect(client, date(2026, 6, 15), date(2026, 8, 13))
        starts = [start for start, _, _ in windows]
        assert starts == sorted(starts)
        assert api.for_endpoint("/usage")[0].query["oldest-date"] == "2026-06-15"

    async def test_range_covers_the_whole_span_without_gaps_or_overlap(self, api, client):
        api.stub_auth()
        api.queue("usage", payload=load("usage_30d"), always=True)
        windows = await self.collect(client, date(2026, 6, 15), date(2026, 8, 13))
        assert windows[0][0] == date(2026, 6, 15)
        assert windows[-1][1] == date(2026, 8, 13)
        for (_, end, _), (next_start, _, _) in pairwise(windows):
            assert next_start - end == timedelta(days=1)

    async def test_empty_windows_are_yielded_not_treated_as_the_end(self, api, client):
        """Walking forward, an empty window only means history hasn't started yet."""
        api.stub_auth()
        api.queue("usage", payload=EMPTY_USAGE)
        api.queue("usage", payload=load("usage_30d"), always=True)
        windows = await self.collect(client, date(2026, 5, 1), date(2026, 8, 13))
        assert len(windows) == api.count("usage") == 4
        assert windows[0][2] == ()
        assert windows[-1][2]

    async def test_a_failing_window_stops_the_walk(self, api, client):
        api.stub_auth()
        api.queue("usage", payload=load("usage_30d"))
        api.queue("usage", status=503, body="upstream unavailable", always=True)
        seen = []
        with pytest.raises(ApiError):
            async for start, _, _ in client.async_iter_usage_range(
                "663701", date(2026, 6, 1), date(2026, 8, 13), chunk_days=30
            ):
                seen.append(start)
        assert seen == [date(2026, 6, 1)]
