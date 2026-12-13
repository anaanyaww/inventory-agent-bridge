from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest

from inventory_agent_bridge.auth.manager import TokenManager
from inventory_agent_bridge.auth.tokens import MemoryTokenStore
from inventory_agent_bridge.store import Store
from inventory_agent_bridge.zoho.client import SEED_WRITES, ZohoClient
from inventory_agent_bridge.zoho.errors import (
    DailyQuotaExhausted,
    InvalidRequest,
    NotFound,
    RateLimited,
    UpstreamError,
    WriteNotAllowed,
    ZohoApiError,
)
from inventory_agent_bridge.zoho.governor import Limits, RateGovernor
from inventory_agent_bridge.zoho.organizations import list_organizations
from tests.conftest import FakeClock, make_tokens
from tests.fakes.fake_zoho import ORG_ID, Failure, FakeZoho


@dataclass
class Env:
    fake: FakeZoho
    client: ZohoClient
    slept: list[float]


@pytest.fixture
async def env(tmp_path: Path, clock: FakeClock) -> AsyncIterator[Env]:
    fake = FakeZoho()
    slept: list[float] = []

    async def no_sleep(seconds: float) -> None:
        slept.append(seconds)

    async with httpx.AsyncClient(transport=httpx.MockTransport(fake.handler)) as http:
        from pydantic import SecretStr

        from inventory_agent_bridge.auth.datacenters import get_datacenter
        from inventory_agent_bridge.auth.oauth import OAuthClient

        oauth = OAuthClient(
            dc=get_datacenter("in"),
            client_id="1000.TESTCLIENT",
            client_secret=SecretStr("test-secret"),
            redirect_uri="http://localhost:8765/oauth/callback",
            http=http,
            clock=clock,
        )
        store = MemoryTokenStore()
        store.save("k", make_tokens(clock))
        tokens = TokenManager(
            oauth=oauth, store=store, key="k", lock_path=tmp_path / "t.lock", clock=clock
        )
        state = Store(tmp_path / "state")
        governor = RateGovernor(state, scope="in:test", limits=Limits(per_minute=100))
        client = ZohoClient(
            http=http,
            tokens=tokens,
            governor=governor,
            organization_id=ORG_ID,
            sleep=no_sleep,
            jitter=lambda: 0.0,
            deadline_s=2,
        )
        try:
            yield Env(fake, client, slept)
        finally:
            state.close()


async def test_get_sends_org_id_and_token_and_counts_calls(env: Env) -> None:
    env.fake.add_item(item_id="11", name="Kurta")
    payload = await env.client.get("/items/11")
    assert payload["item"]["name"] == "Kurta"
    request = env.fake.api_requests()[-1]
    assert request.url.params["organization_id"] == ORG_ID
    assert request.headers["Authorization"] == "Zoho-oauthtoken access-1"
    assert env.client.stats.calls == 1
    assert env.client.stats.by_path == {"GET /items/{id}": 1}
    assert env.client.governor.snapshot().day_used == 1


async def test_organizations_call_omits_org_id(env: Env) -> None:
    orgs = await list_organizations(env.client)
    assert orgs[0].organization_id == ORG_ID
    assert "organization_id" not in env.fake.api_requests()[-1].url.params


async def test_401_refreshes_once_and_retries(env: Env) -> None:
    env.fake.add_item(item_id="11")
    env.fake.expire_tokens()
    await env.client.get("/items/11")
    assert env.fake.token_mints == 1
    assert env.client.stats.refreshes == 1
    assert env.fake.api_requests()[-1].headers["Authorization"] == "Zoho-oauthtoken access-2"


async def test_persistent_401_is_an_error_not_a_loop(env: Env) -> None:
    env.fake.fail_next(Failure(401, {"code": 57, "message": "no"}), times=3)
    with pytest.raises(ZohoApiError, match="after a refresh"):
        await env.client.get("/items")
    assert env.fake.token_mints == 1


async def test_get_retries_5xx_with_backoff(env: Env) -> None:
    env.fake.fail_next(Failure(503), times=2)
    await env.client.get("/items")
    assert env.client.stats.retries == 2
    assert env.slept == [0.5, 1.0]


async def test_get_gives_up_after_two_retries(env: Env) -> None:
    env.fake.fail_next(Failure(500), times=3)
    with pytest.raises(UpstreamError):
        await env.client.get("/items")
    assert len(env.fake.api_requests()) == 3


async def test_transport_errors_are_retried_for_get(env: Env) -> None:
    env.fake.fail_next(Failure(exception=httpx.ConnectError))
    await env.client.get("/items")
    assert env.client.stats.retries == 1


async def test_writes_are_never_retried(env: Env) -> None:
    env.fake.add_item(item_id="11")
    env.fake.fail_next(Failure(502))
    with pytest.raises(UpstreamError):
        await env.client.post("/inventoryadjustments", {"line_items": []})
    assert len(env.fake.api_requests()) == 1
    env.fake.fail_next(Failure(exception=httpx.ReadTimeout))
    with pytest.raises(UpstreamError, match="network error"):
        await env.client.put("/items/11", {"reorder_level": 5})
    assert len(env.fake.api_requests()) == 2


async def test_code_44_sets_shared_cooldown(env: Env) -> None:
    env.fake.fail_next(Failure(429, {"code": 44, "message": "blocked"}))
    with pytest.raises(RateLimited) as exc:
        await env.client.get("/items")
    assert exc.value.retry_after_s == 60
    with pytest.raises(RateLimited):
        await env.client.get("/items")  # refused locally, no HTTP
    assert len(env.fake.api_requests()) == 1
    assert env.client.governor.snapshot().cooldown_reason == "minute_limit"


async def test_retry_after_header_is_honoured(env: Env) -> None:
    env.fake.fail_next(Failure(429, {"code": 44}, headers={"Retry-After": "7"}))
    with pytest.raises(RateLimited) as exc:
        await env.client.get("/items")
    assert exc.value.retry_after_s == 7


async def test_code_45_marks_daily_exhaustion(env: Env) -> None:
    env.fake.fail_next(Failure(429, {"code": 45, "message": "limit of 1000"}))
    with pytest.raises(DailyQuotaExhausted):
        await env.client.get("/items")
    with pytest.raises(DailyQuotaExhausted):
        await env.client.get("/items")
    assert len(env.fake.api_requests()) == 1


async def test_code_1070_retries_once_then_reports(env: Env) -> None:
    env.fake.fail_next(Failure(429, {"code": 1070}))
    await env.client.get("/items")
    env.fake.fail_next(Failure(429, {"code": 1070}), times=2)
    with pytest.raises(RateLimited, match="concurrency"):
        await env.client.get("/items")


async def test_not_found_and_invalid_mapping(env: Env) -> None:
    with pytest.raises(NotFound) as nf:
        await env.client.get("/items/999")
    assert nf.value.agent_code == "not_found"
    env.fake.fail_next(Failure(400, {"code": 1002, "message": "Item does not exist."}))
    with pytest.raises(NotFound):
        await env.client.get("/items/1")
    env.fake.fail_next(Failure(400, {"code": 2, "message": "Invalid value passed for page"}))
    with pytest.raises(InvalidRequest):
        await env.client.get("/items")


async def test_non_zero_code_with_200_is_an_error(env: Env) -> None:
    env.fake.fail_next(Failure(200, {"code": 9, "message": "odd"}))
    with pytest.raises(ZohoApiError, match="code 9"):
        await env.client.get("/items")


async def test_write_allowlist(env: Env) -> None:
    with pytest.raises(WriteNotAllowed):
        await env.client.post("/salesorders", {})
    with pytest.raises(WriteNotAllowed):
        await env.client.put("/salesorders/1", {})
    assert env.fake.api_requests() == []


async def test_seed_profile_may_create_orders(env: Env) -> None:
    env.client._allowed_writes = SEED_WRITES
    with pytest.raises(NotFound):  # fake has no POST /salesorders route, but it was sent
        await env.client.post("/salesorders", {})
    assert len(env.fake.api_requests()) == 1


async def test_deadline_stops_slow_calls(env: Env) -> None:
    env.fake.fail_next(Failure(200, delay_s=5))
    with pytest.raises(UpstreamError, match="no answer within"):
        await env.client.get("/items")


async def test_logs_have_path_templates_not_ids_or_queries(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    env.fake.add_item(item_id="4600000123")
    with caplog.at_level(logging.INFO, logger="inventory_agent_bridge.zoho.client"):
        await env.client.get("/items/4600000123", {"search_text": "secret-customer"})
    record = caplog.records[-1]
    assert record.__dict__["path"] == "/items/{id}"
    text = caplog.text + str(record.__dict__)
    assert "4600000123" not in text
    assert "secret-customer" not in text
    assert ORG_ID not in text
