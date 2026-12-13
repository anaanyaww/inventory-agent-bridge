import json
import stat
from pathlib import Path

from inventory_agent_bridge.auth.tokens import MemoryTokenStore, TokenSet, token_key
from inventory_agent_bridge.store import Store
from tests.conftest import FakeClock, make_tokens


def test_store_kv_roundtrip_and_shared_between_connections(tmp_path: Path) -> None:
    with Store(tmp_path / "s") as a, Store(tmp_path / "s") as b:
        assert a.get("x") is None
        a.set("x", "1")
        a.set("x", "2")
        assert b.get("x") == "2"
        b.delete("x")
        assert a.get("x") is None


def test_state_dir_is_private(tmp_path: Path) -> None:
    with Store(tmp_path / "private"):
        pass
    mode = stat.S_IMODE((tmp_path / "private").stat().st_mode)
    assert mode & 0o077 == 0


def test_token_roundtrip_keeps_secrets_out_of_repr(clock: FakeClock) -> None:
    tokens = make_tokens(clock)
    assert "access-1" not in repr(tokens)
    raw = tokens.to_storage()
    assert json.loads(raw)["refresh_token"] == "refresh-1"
    assert TokenSet.from_storage(raw) == tokens


def test_freshness_uses_skew(clock: FakeClock) -> None:
    assert make_tokens(clock, ttl_min=10).is_fresh(clock())
    assert not make_tokens(clock, ttl_min=5).is_fresh(clock())


def test_memory_store_and_key(clock: FakeClock) -> None:
    store = MemoryTokenStore()
    key = token_key("in", "cid", "seed")
    assert key == "in:cid:seed"
    store.save(key, make_tokens(clock))
    assert store.load(key) is not None
    store.delete(key)
    store.delete(key)  # idempotent
    assert store.load(key) is None


def test_store_waits_for_a_competing_process_during_startup(tmp_path: Path) -> None:
    """Regression: two processes opening a fresh database at once hit 'database is locked'."""
    import sqlite3
    import threading

    state = tmp_path / "race"
    state.mkdir(mode=0o700)
    blocker = sqlite3.connect(state / "state.db", isolation_level=None, check_same_thread=False)
    blocker.execute("BEGIN EXCLUSIVE")  # like another process mid-way through its first open
    release = threading.Timer(0.3, lambda: blocker.execute("COMMIT"))
    release.start()
    try:
        with Store(state) as store:
            store.set("k", "v")
            assert store.get("k") == "v"
            mode = store.conn.execute("PRAGMA journal_mode").fetchone()[0]
            assert mode == "wal"
    finally:
        release.join()
        blocker.close()


def test_retry_locked_gives_up_and_reraises_other_errors() -> None:
    import sqlite3

    import pytest

    from inventory_agent_bridge.store import retry_locked

    calls = 0

    def always_locked() -> None:
        nonlocal calls
        calls += 1
        raise sqlite3.OperationalError("database is locked")

    with pytest.raises(sqlite3.OperationalError, match="locked"):
        retry_locked(always_locked, timeout_s=0.1)
    assert calls > 1

    def other() -> None:
        raise sqlite3.OperationalError("no such table: x")

    with pytest.raises(sqlite3.OperationalError, match="no such table"):
        retry_locked(other)
