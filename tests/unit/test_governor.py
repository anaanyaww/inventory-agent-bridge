from __future__ import annotations

import asyncio
import multiprocessing
from collections.abc import Iterator
from pathlib import Path

import pytest

from inventory_agent_bridge.store import Store
from inventory_agent_bridge.zoho.errors import DailyQuotaExhausted, RateLimited
from inventory_agent_bridge.zoho.governor import Limits, RateGovernor


class Clock:
    def __init__(self) -> None:
        self.t = 1_000_000.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.t

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.t += seconds


_OPEN: list[Store] = []


@pytest.fixture(autouse=True)
def _close_stores() -> Iterator[None]:
    yield
    while _OPEN:
        _OPEN.pop().close()


def make(tmp_path: Path, clock: Clock, **limits: float) -> RateGovernor:
    store = Store(tmp_path / "s")
    _OPEN.append(store)
    return RateGovernor(
        store,
        scope="in:test",
        limits=Limits(**limits),  # type: ignore[arg-type]
        clock=clock,
        sleep=clock.sleep,
    )


async def take(gov: RateGovernor, n: int) -> None:
    for _ in range(n):
        async with gov.slot():
            pass


async def test_minute_budget_waits_briefly_then_proceeds(tmp_path: Path) -> None:
    clock = Clock()
    gov = make(tmp_path, clock, per_minute=5, max_wait_s=60)
    await take(gov, 5)
    clock.t += 58  # the oldest call leaves the window in 2 s
    await take(gov, 1)
    assert clock.slept == [pytest.approx(2.0)]


async def test_minute_budget_fails_fast_instead_of_hanging(tmp_path: Path) -> None:
    clock = Clock()
    gov = make(tmp_path, clock, per_minute=5, max_wait_s=3)
    await take(gov, 5)
    with pytest.raises(RateLimited) as exc:
        await take(gov, 1)
    assert exc.value.retry_after_s == 60
    assert exc.value.agent_code == "rate_limited"
    assert clock.slept == []


async def test_daily_budget_is_rolling_24h(tmp_path: Path) -> None:
    clock = Clock()
    gov = make(tmp_path, clock, per_minute=100, daily_budget=3)
    await take(gov, 3)
    clock.t += 3600
    with pytest.raises(DailyQuotaExhausted) as exc:
        await take(gov, 1)
    assert exc.value.retry_after_s == 86_400 - 3600
    clock.t += 86_400 - 3600 + 1
    await take(gov, 1)  # window rolled


async def test_cooldown_blocks_without_spending_budget(tmp_path: Path) -> None:
    clock = Clock()
    gov = make(tmp_path, clock)
    gov.cooldown(60, "minute_limit")
    with pytest.raises(RateLimited, match="minute_limit"):
        await take(gov, 1)
    gov.cooldown(3600, "daily_limit")
    with pytest.raises(DailyQuotaExhausted):
        await take(gov, 1)
    assert gov.snapshot().day_used == 0
    clock.t += 3601
    await take(gov, 1)


async def test_ledger_is_shared_between_connections(tmp_path: Path) -> None:
    clock = Clock()
    a = make(tmp_path, clock, per_minute=4, max_wait_s=0)
    b = make(tmp_path, clock, per_minute=4, max_wait_s=0)
    await take(a, 3)
    await take(b, 1)
    with pytest.raises(RateLimited):
        await take(a, 1)
    snap = b.snapshot()
    assert (snap.minute_used, snap.day_used, snap.minute_remaining) == (4, 4, 0)


async def test_concurrency_is_capped(tmp_path: Path) -> None:
    gov = make(tmp_path, Clock(), concurrency=2, per_minute=100)
    in_flight = 0
    peak = 0

    async def call() -> None:
        nonlocal in_flight, peak
        async with gov.slot():
            in_flight += 1
            peak = max(peak, in_flight)
            await asyncio.sleep(0.01)
            in_flight -= 1

    await asyncio.gather(*(call() for _ in range(6)))
    assert peak == 2


async def test_snapshot_and_prune(tmp_path: Path) -> None:
    clock = Clock()
    gov = make(tmp_path, clock)
    await take(gov, 2)
    clock.t += 3 * 86_400
    gov.prune()
    snap = gov.snapshot()
    assert snap.day_used == 0
    assert snap.cooldown_reason is None


# ---------------------------------------------------------------- real processes


def _worker(state_dir: str, attempts: int, results: multiprocessing.Queue[int]) -> None:
    async def run() -> int:
        store = Store(Path(state_dir))
        gov = RateGovernor(store, scope="in:mp", limits=Limits(per_minute=10, max_wait_s=0))
        ok = 0
        for _ in range(attempts):
            try:
                async with gov.slot():
                    ok += 1
            except RateLimited:
                pass
        store.close()
        return ok

    results.put(asyncio.run(run()))


def test_two_processes_never_exceed_the_shared_minute_budget(tmp_path: Path) -> None:
    ctx = multiprocessing.get_context("spawn")
    results: multiprocessing.Queue[int] = ctx.Queue()
    procs = [ctx.Process(target=_worker, args=(str(tmp_path), 8, results)) for _ in range(2)]
    for p in procs:
        p.start()
    for p in procs:
        p.join(timeout=120)
        assert p.exitcode == 0
    total = results.get(timeout=30) + results.get(timeout=30)
    assert total == 10  # 16 attempts, exactly the 10-per-minute budget granted
