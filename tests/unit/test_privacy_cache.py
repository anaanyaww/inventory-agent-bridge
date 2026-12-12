import asyncio

import pytest

from inventory_agent_bridge.domain.cache import TTLCache
from inventory_agent_bridge.domain.privacy import clean_text, display_name, was_truncated

# ---------------------------------------------------------------- clean_text


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Khadi Cap​", "Khadi Cap"),  # zero-width space
        ("a‮reversed‬ b", "areversed b"),  # bidi override
        ("x \x1b[31mRED\x1b[0m y", "x RED y"),  # terminal escape
        ("tag\U000e0041\U000e0042 chars", "tag chars"),  # Unicode tag characters
        ("bell\x07 and\x00null", "bell andnull"),
        ("keep\nnewline", "keep\nnewline"),
        ("  many   spaces ", "many spaces"),
        (None, ""),
        (42, "42"),
        ("नमस्ते", "नमस्ते"),  # combining marks are letters' parts, kept
    ],
)
def test_clean_text(raw: object, expected: str) -> None:
    assert clean_text(raw) == expected


def test_clean_text_truncates_with_marker() -> None:
    out = clean_text("x" * 50, max_len=10)
    assert len(out) == 10
    assert out.endswith("…")
    assert was_truncated("x" * 50, out)
    assert not was_truncated("short", clean_text("short"))


@pytest.mark.parametrize(
    ("full", "short"),
    [
        ("Priya Shah", "Priya S."),
        ("Aarav  Kumar  mehta", "Aarav M."),
        ("Madonna", "Madonna"),
        ("", "Unknown customer"),
        (None, "Unknown customer"),
        ("Diya​ Krishnan", "Diya K."),
    ],
)
def test_display_name(full: object, short: str) -> None:
    assert display_name(full) == short


# ---------------------------------------------------------------- cache


class Clock:
    t = 0.0

    def __call__(self) -> float:
        return self.t


async def test_cache_hits_and_expiry() -> None:
    clock = Clock()
    cache = TTLCache(default_ttl_s=10, clock=clock)
    calls = 0

    async def load() -> int:
        nonlocal calls
        calls += 1
        return calls

    assert await cache.get_or_load("k", load) == (1, False)
    assert await cache.get_or_load("k", load) == (1, True)
    clock.t = 11
    assert await cache.get_or_load("k", load) == (2, False)
    assert cache.stats.hits == 1
    assert cache.stats.misses == 2


async def test_cache_single_flight() -> None:
    cache = TTLCache()
    calls = 0

    async def slow() -> str:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.02)
        return "v"

    results = await asyncio.gather(*(cache.get_or_load("k", slow) for _ in range(5)))
    assert calls == 1
    assert [v for v, _ in results] == ["v"] * 5
    assert sum(hit for _, hit in results) == 4


async def test_cache_does_not_store_failures() -> None:
    cache = TTLCache()

    async def boom() -> None:
        raise RuntimeError("zoho down")

    async def ok() -> str:
        return "fine"

    async def waiter() -> object:
        await asyncio.sleep(0)
        return await cache.get_or_load("k", boom)

    results = await asyncio.gather(cache.get_or_load("k", boom), waiter(), return_exceptions=True)
    assert all(isinstance(r, RuntimeError) for r in results)
    assert await cache.get_or_load("k", ok) == ("fine", False)


async def test_cache_lru_bound_ttl_zero_and_invalidate() -> None:
    cache = TTLCache(max_entries=2)

    async def val() -> int:
        return 1

    for key in ("items:a", "items:b", "orders:c"):
        await cache.get_or_load(key, val)
    assert len(cache) == 2  # oldest evicted
    await cache.get_or_load("nocache", val, ttl_s=0)
    assert len(cache) == 2
    assert cache.invalidate("items:") == 1
    assert len(cache) == 1
