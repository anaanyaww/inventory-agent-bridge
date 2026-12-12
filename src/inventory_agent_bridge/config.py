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

    # Self-imposed limits, deliberately below Zoho Free (100/min, 5 concurrent, 1000/day).
    iab_per_minute: int = Field(default=60, ge=1, le=100)
    iab_concurrency: int = Field(default=3, ge=1, le=5)
    iab_daily_budget: int = Field(default=800, ge=1, le=1000)
    iab_max_wait_s: float = Field(default=3.0, ge=0, le=30)
    iab_call_deadline_s: float = Field(default=20.0, ge=1, le=120)

    # Demo / eval agent (never used by the MCP server itself).
    groq_api_key: SecretStr = SecretStr("")
    gemini_api_key: SecretStr = SecretStr("")
    iab_model_chain: str = (
        "groq:openai/gpt-oss-120b,groq:qwen/qwen3.8-27b,groq:openai/gpt-oss-20b,"
        "gemini:gemini-3.8-flash,gemini:gemini-3.1-flash-lite,ollama:qwen3:4b"
    )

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
