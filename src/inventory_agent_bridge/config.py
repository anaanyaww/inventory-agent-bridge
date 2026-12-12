"""Runtime configuration loaded from environment variables and `.env`."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

import platformdirs
from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

DcCode = Literal["in", "com", "eu", "com.au", "jp", "ca", "sa", "com.cn"]


class ConfigError(Exception):
    """Configuration is missing or invalid. The message says which variable to fix."""


def _default_state_dir() -> Path:
    return Path(platformdirs.user_state_dir("inventory-agent-bridge", appauthor=False))


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        frozen=True,
    )

    zoho_dc: DcCode = "in"
    zoho_client_id: str = ""
    zoho_client_secret: SecretStr = SecretStr("")
    zoho_redirect_uri: str = "http://localhost:8765/oauth/callback"
    zoho_organization_id: str | None = None
    zoho_use_pkce: bool = True

    iab_state_dir: Path = Field(default_factory=_default_state_dir)
    iab_log_level: str = "INFO"

    def require_oauth_client(self) -> None:
        missing = [
            name
            for name, value in (
                ("ZOHO_CLIENT_ID", self.zoho_client_id),
                ("ZOHO_CLIENT_SECRET", self.zoho_client_secret.get_secret_value()),
            )
            if not value.strip()
        ]
        if missing:
            raise ConfigError(f"Set {', '.join(missing)} in .env (see .env.example).")


def load_settings() -> Settings:
    """Load settings; `IAB_ENV_FILE` overrides the `.env` location."""
    env_file = os.environ.get("IAB_ENV_FILE", ".env")
    return Settings(_env_file=env_file)
