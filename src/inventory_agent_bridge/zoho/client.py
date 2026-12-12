"""Zoho Inventory HTTP client.

Every request: governor slot -> fresh access token -> request. Policies:
- GETs retry on 5xx / timeouts / transport errors (2 retries, exponential backoff + jitter).
- Writes are never retried automatically (POST is not idempotent) and are allow-listed.
- 401 triggers exactly one token refresh.
- 429 code 44 => shared 60 s cooldown; code 45 => daily exhaustion; code 1070 (concurrency)
  => one short jittered retry for GETs.
- Every call runs under an overall deadline so a tool never hangs the agent.
- Query strings and bodies are never logged (they can carry customer data).
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import random
import re
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Final, Literal

import httpx

from inventory_agent_bridge.auth.datacenters import get_datacenter
from inventory_agent_bridge.auth.manager import TokenManager
from inventory_agent_bridge.zoho.errors import (
    DailyQuotaExhausted,
    InvalidRequest,
    NotFound,
    RateLimited,
    UpstreamError,
    WriteNotAllowed,
    ZohoApiError,
)
from inventory_agent_bridge.zoho.governor import RateGovernor

log = logging.getLogger(__name__)

Method = Literal["GET", "POST", "PUT"]
JsonDict = dict[str, Any]

_GET_RETRIES: Final = 2
_MINUTE_COOLDOWN_S: Final = 60.0
_DAILY_COOLDOWN_S: Final = 3600.0  # Zoho doesn't say when its day resets; recheck hourly

# The only writes the runtime connector may make (see CAPABILITIES.md).
RUNTIME_WRITES: Final[tuple[tuple[str, re.Pattern[str]], ...]] = (
    ("POST", re.compile(r"^/inventoryadjustments$")),
    ("PUT", re.compile(r"^/items/\d+$")),
)
# The seed script may additionally create the fictional demo data.
SEED_WRITES: Final[tuple[tuple[str, re.Pattern[str]], ...]] = (
    *RUNTIME_WRITES,
    ("POST", re.compile(r"^/items$")),
    ("POST", re.compile(r"^/contacts$")),
    ("POST", re.compile(r"^/salesorders$")),
    ("POST", re.compile(r"^/salesorders/\d+/status/confirmed$")),
)


# Per-tool-call counter: set by the MCP layer, incremented for every real HTTP call made while
# serving that tool call (including from awaited helpers). Cache hits never increment it.
_CALL_COUNTER: contextvars.ContextVar[list[int] | None] = contextvars.ContextVar(
    "zoho_call_counter", default=None
)


@contextmanager
def count_calls() -> Iterator[list[int]]:
    """`with count_calls() as n: ...` then `n[0]` is the number of Zoho calls made inside."""
    counter = [0]
    token = _CALL_COUNTER.set(counter)
    try:
        yield counter
    finally:
        _CALL_COUNTER.reset(token)


@dataclass
class CallStats:
    """Counts real HTTP calls made to Zoho (cache hits never reach here)."""

    calls: int = 0
    retries: int = 0
    refreshes: int = 0
    by_path: dict[str, int] = field(default_factory=dict)


class ZohoClient:
    def __init__(
        self,
        *,
        http: httpx.AsyncClient,
        tokens: TokenManager,
        governor: RateGovernor,
        organization_id: str | None,
        allowed_writes: tuple[tuple[str, re.Pattern[str]], ...] = RUNTIME_WRITES,
        deadline_s: float = 20.0,
        sleep: Callable[[float], Any] = asyncio.sleep,
        jitter: Callable[[], float] = random.random,
    ) -> None:
        self._http = http
        self._tokens = tokens
        self.governor = governor
        self.organization_id = organization_id
        self._allowed_writes = allowed_writes
        self._deadline_s = deadline_s
        self._sleep = sleep
        self._jitter = jitter
        self.stats = CallStats()

    async def get(self, path: str, params: Mapping[str, Any] | None = None) -> JsonDict:
        return await self._call("GET", path, params=params)

    async def post(self, path: str, body: JsonDict) -> JsonDict:
        return await self._call("POST", path, body=body)

    async def put(self, path: str, body: JsonDict) -> JsonDict:
        return await self._call("PUT", path, body=body)

    async def _call(
        self,
        method: Method,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        body: JsonDict | None = None,
    ) -> JsonDict:
        if method != "GET" and not any(
            m == method and pattern.match(path) for m, pattern in self._allowed_writes
        ):
            raise WriteNotAllowed(f"{method} {path} is not an allowed write")
        try:
            async with asyncio.timeout(self._deadline_s):
                return await self._with_retries(method, path, params, body)
        except TimeoutError:
            raise UpstreamError(0, None, f"no answer within {self._deadline_s:.0f}s") from None

    async def _with_retries(
        self,
        method: Method,
        path: str,
        params: Mapping[str, Any] | None,
        body: JsonDict | None,
    ) -> JsonDict:
        retryable = method == "GET"
        refreshed = False
        attempt = 0
        while True:
            started = time.monotonic()
            try:
                response = await self._send(method, path, params, body)
            except httpx.TransportError as exc:  # includes timeouts
                if retryable and attempt < _GET_RETRIES:
                    attempt += 1
                    await self._backoff(attempt)
                    continue
                raise UpstreamError(0, None, f"network error: {type(exc).__name__}") from None

            status = response.status_code
            log.info(
                "zoho_call",
                extra={
                    "method": method,
                    "path": _template(path),
                    "status": status,
                    "duration_ms": round((time.monotonic() - started) * 1000),
                    "attempt": attempt,
                },
            )

            if status == httpx.codes.UNAUTHORIZED and not refreshed:
                refreshed = True
                self.stats.refreshes += 1
                rejected = response.request.headers["Authorization"].removeprefix(
                    "Zoho-oauthtoken "
                )
                await self._tokens.after_unauthorized(rejected)
                continue

            payload = _json(response)
            if status == httpx.codes.TOO_MANY_REQUESTS:
                code = payload.get("code")
                if code == 45:
                    self.governor.cooldown(_DAILY_COOLDOWN_S, "daily_limit")
                    raise DailyQuotaExhausted(_DAILY_COOLDOWN_S, "zoho_daily_limit")
                if code == 1070 and retryable and attempt < 1:
                    attempt += 1
                    await self._sleep(0.5 + self._jitter())
                    continue
                if code == 1070:
                    raise RateLimited(2, "zoho_concurrency_limit")
                wait = _retry_after(response) or _MINUTE_COOLDOWN_S
                self.governor.cooldown(wait, "minute_limit")
                raise RateLimited(wait, "zoho_minute_limit")

            if status >= 500:
                if retryable and attempt < _GET_RETRIES:
                    attempt += 1
                    await self._backoff(attempt)
                    continue
                raise UpstreamError(status, payload.get("code"), str(payload.get("message", "")))

            code = payload.get("code")
            message = str(payload.get("message", ""))
            if status == httpx.codes.NOT_FOUND or (
                status == httpx.codes.BAD_REQUEST and "does not exist" in message.lower()
            ):
                raise NotFound(status, code, message)
            if status == httpx.codes.UNAUTHORIZED:
                raise ZohoApiError(status, code, "Zoho rejected the token after a refresh")
            if 400 <= status < 500:
                raise InvalidRequest(status, code, message)
            if code not in (0, None):
                raise ZohoApiError(status, code, message)
            return payload

    async def _send(
        self,
        method: Method,
        path: str,
        params: Mapping[str, Any] | None,
        body: JsonDict | None,
    ) -> httpx.Response:
        query: dict[str, Any] = dict(params or {})
        if self.organization_id and path != "/organizations":
            query["organization_id"] = self.organization_id
        async with self.governor.slot():
            tokens = await self._tokens.current()
            base = get_datacenter(tokens.dc).inventory_base_url(tokens.api_domain)
            self.stats.calls += 1
            if (counter := _CALL_COUNTER.get()) is not None:
                counter[0] += 1
            key = f"{method} {_template(path)}"
            self.stats.by_path[key] = self.stats.by_path.get(key, 0) + 1
            return await self._http.request(
                method,
                base + path,
                params=query,
                json=body,
                headers={
                    "Authorization": f"Zoho-oauthtoken {tokens.access_token.get_secret_value()}"
                },
            )

    async def _backoff(self, attempt: int) -> None:
        self.stats.retries += 1
        base = 0.5 * 2 ** (attempt - 1)
        await self._sleep(base + base * self._jitter())


def _json(response: httpx.Response) -> JsonDict:
    try:
        data = response.json()
    except ValueError:
        return {"code": None, "message": f"non-JSON response (HTTP {response.status_code})"}
    return data if isinstance(data, dict) else {"code": None, "message": "unexpected JSON shape"}


def _retry_after(response: httpx.Response) -> float | None:
    value = response.headers.get("Retry-After")
    try:
        return float(value) if value else None
    except ValueError:
        return None


def _template(path: str) -> str:
    """`/items/4600000123` -> `/items/{id}` so logs and stats never carry record ids."""
    return re.sub(r"/\d+", "/{id}", path)
