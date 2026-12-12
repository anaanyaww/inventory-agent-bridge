"""Wires settings, token storage, OAuth and local state together for CLI and server."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

import httpx

from inventory_agent_bridge.auth.datacenters import DataCenter, get_datacenter
from inventory_agent_bridge.auth.manager import TokenManager
from inventory_agent_bridge.auth.oauth import OAuthClient
from inventory_agent_bridge.auth.tokens import KeyringTokenStore, Profile, TokenStore, token_key
from inventory_agent_bridge.config import Settings
from inventory_agent_bridge.store import Store
from inventory_agent_bridge.zoho.client import RUNTIME_WRITES, SEED_WRITES, ZohoClient
from inventory_agent_bridge.zoho.governor import Limits, RateGovernor

HTTP_TIMEOUT = httpx.Timeout(15.0, connect=5.0)


def new_http_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=HTTP_TIMEOUT, follow_redirects=False)


@dataclass
class Runtime:
    settings: Settings
    dc: DataCenter
    profile: Profile
    http: httpx.AsyncClient
    store: Store
    token_store: TokenStore
    oauth: OAuthClient
    tokens: TokenManager
    governor: RateGovernor
    zoho: ZohoClient

    @property
    def token_key(self) -> str:
        return token_key(self.dc.code, self.settings.zoho_client_id, self.profile)

    @property
    def org_state_key(self) -> str:
        return f"organization_id:{self.dc.code}:{self.settings.zoho_client_id}"

    def organization_id(self) -> str | None:
        return self.settings.zoho_organization_id or self.store.get(self.org_state_key)


@asynccontextmanager
async def open_runtime(
    settings: Settings,
    *,
    profile: Profile = "runtime",
    token_store: TokenStore | None = None,
    http: httpx.AsyncClient | None = None,
) -> AsyncIterator[Runtime]:
    settings.require_oauth_client()
    dc = get_datacenter(settings.zoho_dc)
    own_http = http is None
    client = http or new_http_client()
    store = Store(settings.iab_state_dir)
    tstore = token_store or KeyringTokenStore()
    oauth = OAuthClient(
        dc=dc,
        client_id=settings.zoho_client_id,
        client_secret=settings.zoho_client_secret,
        redirect_uri=settings.zoho_redirect_uri,
        http=client,
    )
    manager = TokenManager(
        oauth=oauth,
        store=tstore,
        key=token_key(dc.code, settings.zoho_client_id, profile),
        lock_path=settings.iab_state_dir / f"token-{profile}.lock",
    )
    governor = RateGovernor(
        store,
        scope=f"{dc.code}:{settings.zoho_client_id}",
        limits=Limits(
            per_minute=settings.iab_per_minute,
            concurrency=settings.iab_concurrency,
            daily_budget=settings.iab_daily_budget,
            max_wait_s=settings.iab_max_wait_s,
        ),
    )
    org_key = f"organization_id:{dc.code}:{settings.zoho_client_id}"
    zoho = ZohoClient(
        http=client,
        tokens=manager,
        governor=governor,
        organization_id=settings.zoho_organization_id or store.get(org_key),
        allowed_writes=SEED_WRITES if profile == "seed" else RUNTIME_WRITES,
        deadline_s=settings.iab_call_deadline_s,
    )
    try:
        yield Runtime(settings, dc, profile, client, store, tstore, oauth, manager, governor, zoho)
    finally:
        store.close()
        if own_http:
            await client.aclose()
