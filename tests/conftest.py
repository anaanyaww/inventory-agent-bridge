from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from pydantic import SecretStr

from inventory_agent_bridge.auth.datacenters import get_datacenter
from inventory_agent_bridge.auth.manager import TokenManager
from inventory_agent_bridge.auth.oauth import RUNTIME_SCOPES, OAuthClient
from inventory_agent_bridge.auth.tokens import MemoryTokenStore, TokenSet
from inventory_agent_bridge.config import Settings

ACCOUNTS = "https://accounts.zoho.in"
API = "https://www.zohoapis.in"


class FakeClock:
    def __init__(self, start: datetime | None = None) -> None:
        self.now = start or datetime(2026, 12, 12, 10, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs: float) -> None:
        self.now += timedelta(**kwargs)


@pytest.fixture(autouse=True)
def _isolate_root_logging() -> Iterator[None]:
    """configure_logging() swaps root handlers; undo it so captured streams don't leak."""
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    yield
    root.handlers[:] = handlers
    root.setLevel(level)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        _env_file=None,
        zoho_dc="in",
        zoho_client_id="1000.TESTCLIENT",
        zoho_client_secret=SecretStr("test-secret"),
        zoho_redirect_uri="http://localhost:8765/oauth/callback",
        iab_state_dir=tmp_path / "state",
    )


@pytest.fixture
async def http() -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient() as client:
        yield client


@pytest.fixture
def oauth(http: httpx.AsyncClient, clock: FakeClock) -> OAuthClient:
    return OAuthClient(
        dc=get_datacenter("in"),
        client_id="1000.TESTCLIENT",
        client_secret=SecretStr("test-secret"),
        redirect_uri="http://localhost:8765/oauth/callback",
        http=http,
        clock=clock,
    )


def make_tokens(clock: FakeClock, *, access: str = "access-1", ttl_min: int = 60) -> TokenSet:
    return TokenSet(
        access_token=SecretStr(access),
        refresh_token=SecretStr("refresh-1"),
        api_domain=API,
        expires_at=clock() + timedelta(minutes=ttl_min),
        scopes=RUNTIME_SCOPES,
        dc="in",
        obtained_at=clock(),
    )


@pytest.fixture
def token_store() -> MemoryTokenStore:
    return MemoryTokenStore()


@pytest.fixture
def manager(
    oauth: OAuthClient, token_store: MemoryTokenStore, clock: FakeClock, tmp_path: Path
) -> TokenManager:
    return TokenManager(
        oauth=oauth, store=token_store, key="k", lock_path=tmp_path / "t.lock", clock=clock
    )
