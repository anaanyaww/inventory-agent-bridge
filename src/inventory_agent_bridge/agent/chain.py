"""Fallback chain over models: free tiers are rate-limited, so the agent degrades, not fails.

Policy per error kind:
- transient (429 / 5xx / network): put that model on cooldown, try the next one now.
- auth (bad key, model unavailable): disable that model for the rest of the session.
- context too long / bad request: raised to the caller (the loop trims history and retries);
  a single oversized request must not knock the primary model out for the whole session.
If every model is cooling down, wait for the soonest one when that is short, otherwise give up.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Sequence
from typing import Any

from inventory_agent_bridge.agent.providers import ChatClient, ChatReply, ModelRef, ProviderError

MAX_IDLE_WAIT_S = 30.0


class ChainExhausted(Exception):
    pass


class ModelChain:
    def __init__(
        self,
        client: ChatClient,
        models: Sequence[ModelRef],
        *,
        max_idle_wait_s: float | None = None,
    ) -> None:
        self._client = client
        self._max_idle_wait_s = max_idle_wait_s
        self.models = [m for m in models if client.has_key(m)]
        if not self.models:
            raise ChainExhausted("No usable model: set an API key or start Ollama.")
        self._cooldown_until: dict[ModelRef, float] = {}
        self._disabled: set[ModelRef] = set()
        self.fallbacks = 0
        self.waited_s = 0.0

    async def complete(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]], **kwargs: Any
    ) -> ChatReply:
        errors: list[str] = []
        limit = MAX_IDLE_WAIT_S if self._max_idle_wait_s is None else self._max_idle_wait_s
        for _round in range(3):
            now = time.monotonic()
            for index, ref in enumerate(self.models):
                if ref in self._disabled or self._cooldown_until.get(ref, 0) > now:
                    continue
                try:
                    reply = await self._client.complete(ref, messages, tools, **kwargs)
                except ProviderError as exc:
                    errors.append(str(exc))
                    if exc.kind == "transient":
                        self._cooldown_until[ref] = time.monotonic() + max(exc.retry_after_s, 5)
                        continue
                    if exc.kind == "auth":
                        self._disabled.add(ref)
                        continue
                    raise
                if index > 0:
                    self.fallbacks += 1
                return reply
            waits = [
                until - time.monotonic()
                for ref, until in self._cooldown_until.items()
                if ref not in self._disabled
            ]
            soonest = min(waits, default=float("inf"))
            if soonest > limit:
                break
            await asyncio.sleep(max(soonest, 0))
            self.waited_s += max(soonest, 0)
        raise ChainExhausted("All models unavailable: " + "; ".join(errors[-4:]))
