"""Rate governor: keeps every process on this machine inside Zoho's Free-plan limits.

Zoho Free plan: 100 requests/min per org (breach => HTTP 429 code 44 and the org is *blocked*),
1000 requests/day (code 45), 5 concurrent calls (code 1070). Zoho sends no rate-limit headers,
so we cannot reconcile against the server; we keep our own ledger and stay well below the caps.

Three layers, all checked before a request leaves:
1. cooldown   - shared; set after Zoho says 44/45 so no process keeps hammering.
2. sliding-window log in SQLite - shared by all processes: per-minute and rolling 24 h counts.
   Check-and-reserve runs in one `BEGIN IMMEDIATE` transaction, so two processes can't both
   take the last slot.
3. concurrency - an in-process semaphore (cross-process overlap is rare and code 1070 is retried
   once by the client).

If a slot would take longer than `max_wait_s`, we raise `RateLimited` immediately instead of
making the agent hang.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass

from inventory_agent_bridge.store import Store
from inventory_agent_bridge.zoho.errors import DailyQuotaExhausted, RateLimited

DAY_S = 86_400.0
MINUTE_S = 60.0


@dataclass(frozen=True, slots=True)
class Limits:
    per_minute: int = 60  # Zoho: 100; headroom for the merchant's other integrations
    concurrency: int = 3  # Zoho Free: 5
    daily_budget: int = 800  # Zoho Free: 1000
    max_wait_s: float = 3.0


@dataclass(frozen=True, slots=True)
class QuotaSnapshot:
    minute_used: int
    minute_limit: int
    day_used: int
    day_budget: int
    cooldown_reason: str | None
    cooldown_remaining_s: float

    @property
    def day_remaining(self) -> int:
        return max(0, self.day_budget - self.day_used)

    @property
    def minute_remaining(self) -> int:
        return max(0, self.minute_limit - self.minute_used)


class RateGovernor:
    def __init__(
        self,
        store: Store,
        *,
        scope: str,
        limits: Limits | None = None,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], object] = asyncio.sleep,
    ) -> None:
        self._db = store.conn
        self._scope = scope  # usually "<dc>:<organization_id>"
        self.limits = limits or Limits()
        self._clock = clock
        self._sleep = sleep
        self._semaphore = asyncio.Semaphore(self.limits.concurrency)
        self._db.executescript(
            """
            CREATE TABLE IF NOT EXISTS quota_ledger (
                scope TEXT NOT NULL,
                ts    REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS quota_ledger_scope_ts ON quota_ledger(scope, ts);
            CREATE TABLE IF NOT EXISTS cooldowns (
                scope  TEXT PRIMARY KEY,
                until  REAL NOT NULL,
                reason TEXT NOT NULL
            );
            """
        )

    @asynccontextmanager
    async def slot(self) -> AsyncIterator[None]:
        """Reserve one API call. Raises RateLimited / DailyQuotaExhausted instead of long waits."""
        waited = 0.0
        while True:
            wait = self._try_reserve()
            if wait == 0.0:
                break
            if waited + wait > self.limits.max_wait_s:
                raise RateLimited(wait, "minute_budget")
            await self._sleep(wait)  # type: ignore[misc]
            waited += wait
        async with self._semaphore:
            yield

    def _try_reserve(self) -> float:
        """Reserve a slot and return 0, or return how long to wait. Raises for hard stops."""
        now = self._clock()
        db = self._db
        db.execute("BEGIN IMMEDIATE")
        try:
            row = db.execute(
                "SELECT until, reason FROM cooldowns WHERE scope = ?", (self._scope,)
            ).fetchone()
            if row is not None and row[0] > now:
                remaining, reason = float(row[0]) - now, str(row[1])
                if reason == "daily_limit":
                    raise DailyQuotaExhausted(remaining, reason)
                raise RateLimited(remaining, reason)

            day_used, day_oldest = db.execute(
                "SELECT COUNT(*), MIN(ts) FROM quota_ledger WHERE scope = ? AND ts > ?",
                (self._scope, now - DAY_S),
            ).fetchone()
            if day_used >= self.limits.daily_budget:
                raise DailyQuotaExhausted(float(day_oldest) + DAY_S - now, "daily_budget")

            minute_used, minute_oldest = db.execute(
                "SELECT COUNT(*), MIN(ts) FROM quota_ledger WHERE scope = ? AND ts > ?",
                (self._scope, now - MINUTE_S),
            ).fetchone()
            if minute_used >= self.limits.per_minute:
                db.execute("ROLLBACK")
                return max(0.05, float(minute_oldest) + MINUTE_S - now)

            db.execute("INSERT INTO quota_ledger(scope, ts) VALUES(?, ?)", (self._scope, now))
            db.execute("COMMIT")
            return 0.0
        except BaseException:
            if db.in_transaction:
                db.execute("ROLLBACK")
            raise

    def cooldown(self, seconds: float, reason: str) -> None:
        """Called when Zoho itself says stop (codes 44 / 45). Shared by every process."""
        until = self._clock() + seconds
        self._db.execute(
            "INSERT INTO cooldowns(scope, until, reason) VALUES(?, ?, ?) "
            "ON CONFLICT(scope) DO UPDATE SET until = MAX(until, excluded.until), "
            "reason = excluded.reason",
            (self._scope, until, reason),
        )

    def snapshot(self) -> QuotaSnapshot:
        now = self._clock()
        minute_used = self._count_since(now - MINUTE_S)
        day_used = self._count_since(now - DAY_S)
        row = self._db.execute(
            "SELECT until, reason FROM cooldowns WHERE scope = ? AND until > ?",
            (self._scope, now),
        ).fetchone()
        return QuotaSnapshot(
            minute_used=minute_used,
            minute_limit=self.limits.per_minute,
            day_used=day_used,
            day_budget=self.limits.daily_budget,
            cooldown_reason=None if row is None else str(row[1]),
            cooldown_remaining_s=0.0 if row is None else float(row[0]) - now,
        )

    def prune(self) -> None:
        self._db.execute(
            "DELETE FROM quota_ledger WHERE scope = ? AND ts < ?",
            (self._scope, self._clock() - 2 * DAY_S),
        )

    def _count_since(self, since: float) -> int:
        row = self._db.execute(
            "SELECT COUNT(*) FROM quota_ledger WHERE scope = ? AND ts > ?", (self._scope, since)
        ).fetchone()
        return int(row[0])
