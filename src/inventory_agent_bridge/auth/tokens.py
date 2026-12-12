"""Token model and storage (macOS Keychain via `keyring`)."""

from __future__ import annotations

import contextlib
import json
from datetime import datetime, timedelta
from typing import Literal, Protocol

import keyring
import keyring.errors
from pydantic import BaseModel, ConfigDict, SecretStr

Profile = Literal["runtime", "seed"]

KEYRING_SERVICE = "inventory-agent-bridge"
REFRESH_SKEW = timedelta(minutes=5)


class TokenSet(BaseModel):
    model_config = ConfigDict(frozen=True)

    access_token: SecretStr
    refresh_token: SecretStr
    api_domain: str
    expires_at: datetime
    scopes: tuple[str, ...]
    dc: str
    obtained_at: datetime

    def is_fresh(self, now: datetime) -> bool:
        return now + REFRESH_SKEW < self.expires_at

    def to_storage(self) -> str:
        data = self.model_dump(mode="json")
        data["access_token"] = self.access_token.get_secret_value()
        data["refresh_token"] = self.refresh_token.get_secret_value()
        return json.dumps(data)

    @classmethod
    def from_storage(cls, raw: str) -> TokenSet:
        return cls.model_validate_json(raw)


def token_key(dc: str, client_id: str, profile: Profile) -> str:
    return f"{dc}:{client_id}:{profile}"


class TokenStore(Protocol):
    def load(self, key: str) -> TokenSet | None: ...
    def save(self, key: str, tokens: TokenSet) -> None: ...
    def delete(self, key: str) -> None: ...


class KeyringTokenStore:
    """Stores tokens in the OS keychain (encrypted at rest, per-user)."""

    def __init__(self, service: str = KEYRING_SERVICE) -> None:
        self._service = service

    def load(self, key: str) -> TokenSet | None:
        raw = keyring.get_password(self._service, key)
        return TokenSet.from_storage(raw) if raw else None

    def save(self, key: str, tokens: TokenSet) -> None:
        keyring.set_password(self._service, key, tokens.to_storage())

    def delete(self, key: str) -> None:
        with contextlib.suppress(keyring.errors.PasswordDeleteError):
            keyring.delete_password(self._service, key)


class MemoryTokenStore:
    """In-memory store for tests."""

    def __init__(self) -> None:
        self.data: dict[str, str] = {}

    def load(self, key: str) -> TokenSet | None:
        raw = self.data.get(key)
        return TokenSet.from_storage(raw) if raw else None

    def save(self, key: str, tokens: TokenSet) -> None:
        self.data[key] = tokens.to_storage()

    def delete(self, key: str) -> None:
        self.data.pop(key, None)
