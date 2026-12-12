"""Hands out fresh access tokens, refreshing them safely across processes.

Zoho allows only 10 access-token requests per 10 minutes per client. Several processes (the MCP
server, the CLI, the eval harness) share one refresh token, so:
- the current access token is persisted next to the refresh token and reused until near expiry;
- refreshes are single-flight inside a process (asyncio lock) and across processes (flock);
- after taking the lock we re-read the store, because another process may have just refreshed.
"""

from __future__ import annotations

import asyncio
import fcntl
import os
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from inventory_agent_bridge.auth.errors import AuthRequired
from inventory_agent_bridge.auth.oauth import Clock, OAuthClient, utcnow
from inventory_agent_bridge.auth.tokens import TokenSet, TokenStore

_LOCK_TIMEOUT_S = 15.0


def _acquire_flock(path: Path, timeout_s: float) -> int:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except BlockingIOError:
            if time.monotonic() > deadline:
                os.close(fd)
                raise TimeoutError(f"could not lock {path.name} within {timeout_s}s") from None
            time.sleep(0.05)


@asynccontextmanager
async def interprocess_lock(path: Path, timeout_s: float = _LOCK_TIMEOUT_S) -> AsyncIterator[None]:
    fd = await asyncio.to_thread(_acquire_flock, path, timeout_s)
    try:
        yield
    finally:
        os.close(fd)  # closing the descriptor releases the flock


class TokenManager:
    def __init__(
        self,
        *,
        oauth: OAuthClient,
        store: TokenStore,
        key: str,
        lock_path: Path,
        clock: Clock = utcnow,
    ) -> None:
        self._oauth = oauth
        self._store = store
        self._key = key
        self._lock_path = lock_path
        self._clock = clock
        self._lock = asyncio.Lock()
        self.refresh_count = 0  # observability: how many access tokens this process minted

    def peek(self) -> TokenSet | None:
        return self._store.load(self._key)

    async def current(self) -> TokenSet:
        """A token set whose access token is valid for at least a few more minutes."""
        tokens = self._load()
        if tokens.is_fresh(self._clock()):
            return tokens
        return await self._refresh(rejected=None)

    async def after_unauthorized(self, rejected_access_token: str) -> TokenSet:
        """Called when Zoho answered 401 to `rejected_access_token`."""
        return await self._refresh(rejected=rejected_access_token)

    def _load(self) -> TokenSet:
        tokens = self._store.load(self._key)
        if tokens is None:
            raise AuthRequired("Not logged in to Zoho. Run `uv run iab auth login`.")
        return tokens

    async def _refresh(self, *, rejected: str | None) -> TokenSet:
        async with self._lock, interprocess_lock(self._lock_path):
            tokens = self._load()
            current = tokens.access_token.get_secret_value()
            someone_else_refreshed = rejected is not None and current != rejected
            if tokens.is_fresh(self._clock()) and (rejected is None or someone_else_refreshed):
                return tokens
            grant = await self._oauth.refresh(tokens.refresh_token)
            updated = tokens.model_copy(
                update={
                    "access_token": grant.access_token,
                    "api_domain": grant.api_domain,
                    "expires_at": grant.expires_at,
                    "obtained_at": self._clock(),
                }
            )
            self._store.save(self._key, updated)
            self.refresh_count += 1
            return updated
