"""Shared builders: a fully wired connector on top of the fake Zoho (no network, no keychain)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
from pydantic import SecretStr

from inventory_agent_bridge.auth.datacenters import get_datacenter
from inventory_agent_bridge.auth.manager import TokenManager
from inventory_agent_bridge.auth.oauth import RUNTIME_SCOPES, OAuthClient
from inventory_agent_bridge.auth.tokens import MemoryTokenStore, TokenSet
from inventory_agent_bridge.store import Store
from inventory_agent_bridge.surface.server import Services
from inventory_agent_bridge.zoho.client import ZohoClient
from inventory_agent_bridge.zoho.governor import Limits, RateGovernor
from tests.fakes.fake_zoho import ORG_ID, FakeZoho


@dataclass
class Wired:
    fake: FakeZoho
    services: Services
    store: Store


@asynccontextmanager
async def wired_services(
    state_dir: Path,
    fake: FakeZoho | None = None,
    limits: Limits | None = None,
    *,
    with_store: bool = False,
) -> AsyncIterator[Wired]:
    fake = fake or FakeZoho.from_fixtures()
    now = datetime.now(UTC)
    tokens = TokenSet(
        access_token=SecretStr("access-1"),
        refresh_token=SecretStr("refresh-1"),
        api_domain="https://www.zohoapis.in",
        expires_at=now + timedelta(hours=1),
        scopes=RUNTIME_SCOPES,
        dc="in",
        obtained_at=now,
    )
    token_store = MemoryTokenStore()
    token_store.save("k", tokens)

    async def no_sleep(_: float) -> None:
        return None

    async with httpx.AsyncClient(transport=httpx.MockTransport(fake.handler)) as http:
        oauth = OAuthClient(
            dc=get_datacenter("in"),
            client_id="1000.TESTCLIENT",
            client_secret=SecretStr("test-secret"),
            redirect_uri="http://localhost:8765/oauth/callback",
            http=http,
        )
        manager = TokenManager(
            oauth=oauth, store=token_store, key="k", lock_path=state_dir / "t.lock"
        )
        store = Store(state_dir)
        governor = RateGovernor(store, scope="in:test", limits=limits or Limits(per_minute=100))
        client = ZohoClient(
            http=http,
            tokens=manager,
            governor=governor,
            organization_id=ORG_ID,
            sleep=no_sleep,
            jitter=lambda: 0.0,
        )
        services = Services.build(
            client=client,
            governor=governor,
            tokens=manager,
            data_center="in",
            store=store if with_store else None,
        )
        try:
            yield Wired(fake, services, store)
        finally:
            store.close()
