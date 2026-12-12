import asyncio
from pathlib import Path

import pytest
import respx

from inventory_agent_bridge.auth.errors import AuthRequired
from inventory_agent_bridge.auth.manager import TokenManager, interprocess_lock
from inventory_agent_bridge.auth.tokens import MemoryTokenStore
from tests.conftest import ACCOUNTS, FakeClock, make_tokens

TOKEN_URL = f"{ACCOUNTS}/oauth/v2/token"


def _refresh_ok(access: str = "access-2") -> dict[str, object]:
    return {"access_token": access, "api_domain": "https://www.zohoapis.in", "expires_in": 3600}


async def test_not_logged_in_raises_auth_required(manager: TokenManager) -> None:
    with pytest.raises(AuthRequired, match="iab auth login"):
        await manager.current()


@respx.mock
async def test_fresh_token_is_reused_without_http(
    manager: TokenManager, token_store: MemoryTokenStore, clock: FakeClock
) -> None:
    token_store.save("k", make_tokens(clock))
    route = respx.post(TOKEN_URL)
    tokens = await manager.current()
    assert tokens.access_token.get_secret_value() == "access-1"
    assert route.call_count == 0


@respx.mock
async def test_refreshes_proactively_within_skew(
    manager: TokenManager, token_store: MemoryTokenStore, clock: FakeClock
) -> None:
    token_store.save("k", make_tokens(clock, ttl_min=4))  # inside the 5-minute skew
    respx.post(TOKEN_URL).respond(json=_refresh_ok())
    tokens = await manager.current()
    assert tokens.access_token.get_secret_value() == "access-2"
    stored = token_store.load("k")
    assert stored is not None
    assert stored.access_token.get_secret_value() == "access-2"
    assert stored.refresh_token.get_secret_value() == "refresh-1"  # refresh token is kept


@respx.mock
async def test_concurrent_callers_share_one_refresh(
    manager: TokenManager, token_store: MemoryTokenStore, clock: FakeClock
) -> None:
    token_store.save("k", make_tokens(clock, ttl_min=0))
    route = respx.post(TOKEN_URL).respond(json=_refresh_ok())
    results = await asyncio.gather(*(manager.current() for _ in range(8)))
    assert {r.access_token.get_secret_value() for r in results} == {"access-2"}
    assert route.call_count == 1
    assert manager.refresh_count == 1


@respx.mock
async def test_unauthorized_forces_refresh_even_if_not_expired(
    manager: TokenManager, token_store: MemoryTokenStore, clock: FakeClock
) -> None:
    token_store.save("k", make_tokens(clock))
    route = respx.post(TOKEN_URL).respond(json=_refresh_ok())
    tokens = await manager.after_unauthorized("access-1")
    assert tokens.access_token.get_secret_value() == "access-2"
    assert route.call_count == 1


@respx.mock
async def test_unauthorized_with_stale_token_uses_newer_stored_token(
    manager: TokenManager, token_store: MemoryTokenStore, clock: FakeClock
) -> None:
    # Another process already refreshed: the store holds access-9, we were rejected with access-1.
    token_store.save("k", make_tokens(clock, access="access-9"))
    route = respx.post(TOKEN_URL)
    tokens = await manager.after_unauthorized("access-1")
    assert tokens.access_token.get_secret_value() == "access-9"
    assert route.call_count == 0


async def test_interprocess_lock_is_exclusive(tmp_path: Path) -> None:
    path = tmp_path / "x.lock"
    async with interprocess_lock(path):
        with pytest.raises(TimeoutError):
            async with interprocess_lock(path, timeout_s=0.2):
                pass  # pragma: no cover
    async with interprocess_lock(path, timeout_s=0.2):
        pass  # released after the first block
