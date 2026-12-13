"""Local state in SQLite (WAL), shared by every process on this machine.

Holds non-secret state only: selected organization, quota ledger, proposals, audit log.
Secrets live in the OS keychain, never here.
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable
from pathlib import Path
from types import TracebackType
from typing import TypeVar

T = TypeVar("T")

_STARTUP_RETRY_S = 15.0

_SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def retry_locked(action: Callable[[], T], timeout_s: float = _STARTUP_RETRY_S) -> T:
    deadline = time.monotonic() + timeout_s
    delay = 0.02
    while True:
        try:
            return action()
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc).lower() or time.monotonic() > deadline:
                raise
            time.sleep(delay)
            delay = min(delay * 2, 0.5)


class Store:
    def __init__(self, state_dir: Path) -> None:
        state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = state_dir / "state.db"
        self._conn = sqlite3.connect(self.path, timeout=10.0, isolation_level=None)
        self._conn.execute("PRAGMA busy_timeout=10000")
        # Switching to WAL needs an exclusive lock that SQLite does not wait for, so two
        # processes opening a brand-new database at the same moment could fail with
        # "database is locked". The mode is stored in the file: only the first open switches.
        mode = self._conn.execute("PRAGMA journal_mode").fetchone()[0]
        if str(mode).lower() != "wal":
            retry_locked(lambda: self._conn.execute("PRAGMA journal_mode=WAL"))
        self.executescript(_SCHEMA)

    def executescript(self, sql: str) -> None:
        """Schema creation, retried briefly if another process holds the startup lock."""
        retry_locked(lambda: self._conn.executescript(sql))

    @property
    def conn(self) -> sqlite3.Connection:
        return self._conn

    def get(self, key: str) -> str | None:
        row = self._conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
        return None if row is None else str(row[0])

    def set(self, key: str, value: str) -> None:
        self._conn.execute(
            "INSERT INTO kv(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    def delete(self, key: str) -> None:
        self._conn.execute("DELETE FROM kv WHERE key = ?", (key,))

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> Store:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()
