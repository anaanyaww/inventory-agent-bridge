"""Small async TTL + LRU cache with single-flight loading.

It stores *shaped* domain objects (already minimized and sanitized), never raw Zoho payloads,
so customer PII from Zoho responses does not sit in memory beyond parsing.
Concurrent requests for the same key share one in-flight load (one Zoho call, not N).
Failures are never cached.
"""

from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any


@dataclass
class CacheStats:
    hits: int = 0
    misses: int = 0


class TTLCache:
    def __init__(
        self,
        *,
        default_ttl_s: float = 60.0,
        max_entries: int = 256,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._default_ttl = default_ttl_s
        self._max = max_entries
        self._clock = clock
        self._data: OrderedDict[str, tuple[float, Any]] = OrderedDict()
        self._inflight: dict[str, asyncio.Future[Any]] = {}
        self.stats = CacheStats()

    async def get_or_load(
        self, key: str, loader: Callable[[], Awaitable[Any]], ttl_s: float | None = None
    ) -> tuple[Any, bool]:
        """Return (value, cache_hit)."""
        now = self._clock()
        entry = self._data.get(key)
        if entry is not None and entry[0] > now:
            self._data.move_to_end(key)
            self.stats.hits += 1
            return entry[1], True
        if entry is not None:
            del self._data[key]

        if (pending := self._inflight.get(key)) is not None:
            self.stats.hits += 1
            return await asyncio.shield(pending), True

        self.stats.misses += 1
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._inflight[key] = future
        try:
            value = await loader()
        except BaseException as exc:
            future.set_exception(exc)
            future.exception()  # mark retrieved: waiters re-raise, nobody else must
            raise
        else:
            future.set_result(value)
            ttl = self._default_ttl if ttl_s is None else ttl_s
            if ttl > 0:
                self._data[key] = (self._clock() + ttl, value)
                self._data.move_to_end(key)
                while len(self._data) > self._max:
                    self._data.popitem(last=False)
            return value, False
        finally:
            self._inflight.pop(key, None)

    def invalidate(self, prefix: str = "") -> int:
        keys = [k for k in self._data if k.startswith(prefix)]
        for key in keys:
            del self._data[key]
        return len(keys)

    def __len__(self) -> int:
        return len(self._data)
