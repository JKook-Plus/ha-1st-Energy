"""Async client for the EL Retail customer portal's private API.

Undocumented, and worked out from one customer's browser capture, so it may
change without notice. It is much simpler than the original portal's API:

* `POST /api/users/validate-user` with the username and password returns a
  token. No captcha or app token is involved.
* Every other request sends that token as `Authorization: Bearer`. The API
  answers a request without one with 401 and `www-authenticate: Bearer`.
* Every request carries `brand-code`, which tells the platform which of the
  retailers it serves the login belongs to.

The token's lifetime isn't known. It is used until the API refuses it, then
one fresh login is tried before the refusal counts as a bad password.

No Home Assistant imports: this module takes an `aiohttp.ClientSession` and
returns domain objects.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib.parse import quote

import aiohttp

from ..domain import (
    Account,
    DayTotals,
    ElrAccount,
    ElrFinancials,
    IntervalDay,
    Invoice,
    MonthlyUsage,
)
from .auth import Token, decode_jwt_expiry
from .client import DEFAULT_TIMEOUT, USER_AGENT
from .el_retail_parsers import (
    login_messages,
    parse_accounts,
    parse_daily_totals,
    parse_financials,
    parse_interval_day,
    parse_invoices,
    parse_login,
    parse_usage_chart,
)
from .exceptions import ApiError, AuthenticationError, FirstEnergyError

_LOGGER = logging.getLogger(__name__)

API_BASE = "https://myaccount-api.elr.1stenergy.com.au"
PORTAL_BASE = "https://myaccount.elr.1stenergy.com.au"
# What the 1st Energy portal sends. The platform also serves other brands.
BRAND_CODE = "1STNRG_DIRECT"

# Used when the token's expiry can't be read. Guessing long costs one refused
# request and a fresh login; guessing short would send the password more often.
FALLBACK_TOKEN_LIFETIME = timedelta(hours=23)

# Bills and payments per request. Enough to reach the next unpaid bill, which
# is always among the most recent.
TRANSACTION_ROWS = 10


class ElrClient:
    """Typed access to the EL Retail endpoints this integration uses."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        username: str,
        password: str,
        *,
        api_base: str = API_BASE,
    ) -> None:
        self._session = session
        self._username = username
        self._password = password
        self._api = api_base.rstrip("/")
        self._token: Token | None = None
        # The poll's requests run one after another, but a reauth flow can
        # overlap them, and two logins at once would send the password twice.
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------ transport

    def _headers(self) -> dict[str, str]:
        return {
            "accept": "application/json",
            "content-type": "application/json",
            "brand-code": BRAND_CODE,
            "origin": PORTAL_BASE,
            "referer": f"{PORTAL_BASE}/",
            "user-agent": USER_AGENT,
        }

    async def _async_request(
        self, method: str, path: str, *, token: str | None = None, body: Any = None
    ) -> tuple[int, str, dict[str, str]]:
        headers = self._headers()
        if token is not None:
            headers["authorization"] = f"Bearer {token}"
        try:
            async with self._session.request(
                method, f"{self._api}{path}", headers=headers, json=body,
                timeout=DEFAULT_TIMEOUT,
            ) as response:
                text = await response.text()
                _LOGGER.debug("%s %s -> HTTP %s", method, path.split("?")[0], response.status)
                return response.status, text, dict(response.headers)
        except aiohttp.ClientError as err:
            raise FirstEnergyError(f"request to {path} failed: {err}") from err
        except TimeoutError as err:
            raise FirstEnergyError(f"request to {path} timed out") from err

    async def _async_login(self) -> str:
        status, text, headers = await self._async_request(
            "POST", "/api/users/validate-user",
            body={"userName": self._username, "password": self._password},
        )
        if status == 401:
            raise AuthenticationError(status, text, headers)
        if status != 200:
            # Not a wrong password: a 400 more likely means the API wants a
            # different request now, and a Cloudflare challenge (403 with
            # `cf-mitigated`) is a block on this connection.
            raise ApiError(status, text, headers)
        try:
            payload = json.loads(text)
        except ValueError as err:
            raise ApiError(200, f"login response was not JSON: {text[:200]}") from err
        token = parse_login(payload)
        if token is None:
            _LOGGER.debug("Login refused: %s", login_messages(payload) or "no reason given")
            raise AuthenticationError(200, text, headers)

        expiry = decode_jwt_expiry(token) or datetime.now(UTC) + FALLBACK_TOKEN_LIFETIME
        self._token = Token(token, expiry)
        _LOGGER.debug("Logged in to EL Retail, token expires %s", expiry.isoformat())
        return token

    async def _async_token(self) -> str:
        async with self._lock:
            if self._token and self._token.is_fresh:
                return self._token.value
            return await self._async_login()

    async def _async_get(self, path: str) -> Any:
        """GET with one fresh login and retry if the token is refused.

        A second refusal, straight after a successful login, means the
        password still works but the account can't see this resource, or
        the API changed. Either way, asking for the password again is the
        only thing Home Assistant can do about it.
        """
        for attempt in (1, 2):
            token = await self._async_token()
            status, text, headers = await self._async_request("GET", path, token=token)
            if status == 401 and attempt == 1:
                _LOGGER.debug("401 on %s; logging in again", path)
                self._token = None
                continue
            if status == 401:
                raise AuthenticationError(status, text, headers)
            if not 200 <= status < 300:
                raise ApiError(status, text, headers)
            if status == 204 or not text:
                return None
            try:
                return json.loads(text)
            except ValueError as err:
                raise ApiError(status, f"{path}: response was not JSON: {text[:200]}") from err
        raise FirstEnergyError(f"unreachable retry state for {path}")

    # ------------------------------------------------------------ endpoints

    async def async_validate_credentials(self) -> None:
        """Prove the username and password work. Used by the config flow."""
        async with self._lock:
            self._token = None
            await self._async_login()

    async def async_get_elr_accounts(self) -> tuple[ElrAccount, ...]:
        return parse_accounts(await self._async_get("/api/users/accounts"))

    async def async_get_accounts(self) -> tuple[Account, ...]:
        """The accounts in the shape the config flow lists for either portal."""
        return tuple(a.as_account() for a in await self.async_get_elr_accounts())

    async def async_get_financials(self, account_number: str) -> ElrFinancials:
        return parse_financials(
            await self._async_get(f"/api/accounts/{quote(account_number)}/financials"))

    async def async_get_invoices(self, account_number: str) -> tuple[Invoice, ...]:
        return parse_invoices(await self._async_get(
            f"/api/accounts/{quote(account_number)}/transactions"
            f"?rows={TRANSACTION_ROWS}&page=1"))

    async def _async_get_chart(
        self, utility_account_id: str, period: str, interval: str, mode: str
    ) -> Any:
        return await self._async_get(
            f"/api/utility/{quote(utility_account_id)}/usage-chart"
            f"?{period}&productType=POWER&viewInterval={interval}&viewMode={mode}")

    async def async_get_monthly_usage(
        self, utility_account_id: str, year: int
    ) -> tuple[MonthlyUsage, ...]:
        """Electricity by month for one calendar year."""
        return parse_usage_chart(
            await self._async_get_chart(utility_account_id, f"year={year}", "year", "USAGE"),
            year)

    async def async_get_daily_totals(
        self, utility_account_id: str, month: date
    ) -> tuple[DayTotals, ...]:
        """Electricity and its cost by day for the month `month` falls in."""
        month = month.replace(day=1)
        period = f"year={month.year}&month={month.month}"
        usage, cost = [
            await self._async_get_chart(utility_account_id, period, "month", mode)
            for mode in ("USAGE", "COST")
        ]
        return parse_daily_totals(usage, cost, month)

    async def async_get_interval_day(self, utility_account_id: str, day: date) -> IntervalDay:
        """One day's electricity and cost, at the meter's own resolution."""
        period = f"year={day.year}&month={day.month}&day={day.day}"
        usage, cost = [
            await self._async_get_chart(utility_account_id, period, "day", mode)
            for mode in ("USAGE", "COST")
        ]
        return parse_interval_day(usage, cost, day)
