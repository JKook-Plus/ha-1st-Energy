"""A real HTTP server standing in for the EL Retail API.

The same approach as `fake_api.py`: responses are served over loopback, so the
client's genuine aiohttp path runs, and tests inspect what was sent.
"""

from __future__ import annotations

import json
from collections import defaultdict, deque
from typing import Any

from aiohttp import web
from aiohttp.test_utils import TestServer
from fake_api import RecordedRequest

# What the live API answered a login with unknown credentials, in Dec 2026.
UNAUTHORIZED = json.dumps({
    "type": "https://tools.ietf.org/html/rfc7235#section-3.1",
    "title": "Unauthorized", "status": 401, "traceId": "00-test-00",
})
APP_HEADERS = {"x-powered-by": "ASP.NET"}

ROUTES = {
    "login": ("POST", "/api/users/validate-user"),
    "accounts": ("GET", "/api/users/accounts"),
    "financials": ("GET", "/api/accounts/{account}/financials"),
    "transactions": ("GET", "/api/accounts/{account}/transactions"),
    "usage": ("GET", "/api/utility/{utility}/usage-chart"),
}


class FakeElrApi:
    """Queue responses per endpoint, then inspect what the client sent."""

    def __init__(self) -> None:
        self.requests: list[RecordedRequest] = []
        self._queued: dict[str, deque[tuple[int, str, dict[str, str]]]] = defaultdict(deque)
        self._fallback: dict[str, tuple[int, str, dict[str, str]]] = {}
        self.server: TestServer | None = None
        self.base_url = ""

    def queue(
        self,
        endpoint: str,
        *,
        status: int = 200,
        payload: Any = None,
        body: str | None = None,
        headers: dict[str, str] | None = None,
        always: bool = False,
    ) -> None:
        """Add one response. `always` makes it the fallback once the queue drains."""
        if endpoint not in ROUTES:
            raise ValueError(f"unknown endpoint {endpoint!r}")
        text = body if body is not None else json.dumps(payload)
        entry = (status, text, {**APP_HEADERS, **(headers or {})})
        if always:
            self._fallback[endpoint] = entry
        else:
            self._queued[endpoint].append(entry)

    def stub_login(self, token: str = "elr-token-1") -> None:
        self.queue("login", always=True, payload={
            "result": {"userName": "user@example.com", "displayName": "x", "token": token},
            "isSuccess": True, "messages": [],
        })

    def sent(self, endpoint: str) -> list[RecordedRequest]:
        method, template = ROUTES[endpoint]
        head = template.split("{")[0]
        tail = template.rsplit("}", 1)[-1] if "}" in template else ""
        return [
            r for r in self.requests
            if r.method == method and r.path.startswith(head) and r.path.endswith(tail)
        ]

    async def _handle(self, endpoint: str, request: web.Request) -> web.Response:
        self.requests.append(RecordedRequest(
            request.method, request.path, dict(request.query),
            {k.lower(): v for k, v in request.headers.items()},
            await request.text(),
        ))
        if self._queued[endpoint]:
            status, text, headers = self._queued[endpoint].popleft()
        elif endpoint in self._fallback:
            status, text, headers = self._fallback[endpoint]
        else:
            status, text, headers = 500, f"no response queued for {endpoint}", {}
        return web.Response(
            status=status, text=text if status != 204 else None,
            headers={"content-type": "application/json", **headers},
        )

    async def start(self) -> str:
        app = web.Application()

        def route(endpoint: str):
            async def handler(request: web.Request) -> web.Response:
                return await self._handle(endpoint, request)
            return handler

        for endpoint, (method, path) in ROUTES.items():
            app.router.add_route(method, path, route(endpoint))

        self.server = TestServer(app)
        await self.server.start_server()
        self.base_url = str(self.server.make_url("")).rstrip("/")
        return self.base_url

    async def stop(self) -> None:
        if self.server is not None:
            await self.server.close()
