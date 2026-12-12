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
