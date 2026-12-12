"""Zoho OAuth 2.0 protocol calls: authorize URL, code exchange, refresh, revoke.

Facts this module relies on (Zoho accounts docs, checked 2026-12-12):
- Authorization codes are single-use and short-lived (60-120 s), so they are exchanged at once.
- Access tokens live 1 hour (`expires_in`); refresh responses carry no new refresh token.
- A client may mint only 10 access tokens per 10 minutes; beyond that Zoho answers
  `{"error": "Access Denied", "error_description": "You have made too many requests..."}`.
- Zoho can answer HTTP 200 with an `error` field, so the body is always inspected.
"""

from __future__ import annotations

import base64
import hashlib
import logging
import secrets
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final
from urllib.parse import urlencode

import httpx
from pydantic import SecretStr

from inventory_agent_bridge.auth.datacenters import DataCenter, is_trusted_api_domain
from inventory_agent_bridge.auth.errors import AuthThrottled, OAuthError
from inventory_agent_bridge.auth.tokens import Profile, TokenSet

log = logging.getLogger(__name__)

Clock = Callable[[], datetime]


def utcnow() -> datetime:
    return datetime.now(UTC)


# Least privilege: the runtime token can read and make the two guarded writes, nothing else.
RUNTIME_SCOPES: Final[tuple[str, ...]] = (
    "ZohoInventory.settings.READ",
    "ZohoInventory.items.READ",
    "ZohoInventory.items.UPDATE",
    "ZohoInventory.salesorders.READ",
    "ZohoInventory.inventoryadjustments.READ",
    "ZohoInventory.inventoryadjustments.CREATE",
)
# The seed profile additionally creates the fictional demo data.
SEED_SCOPES: Final[tuple[str, ...]] = (
    *RUNTIME_SCOPES,
    "ZohoInventory.items.CREATE",
    "ZohoInventory.contacts.READ",
    "ZohoInventory.contacts.CREATE",
    "ZohoInventory.salesorders.CREATE",
    "ZohoInventory.salesorders.UPDATE",
)
SCOPES: Final[dict[Profile, tuple[str, ...]]] = {"runtime": RUNTIME_SCOPES, "seed": SEED_SCOPES}

_ERROR_HINTS: Final[dict[str, str]] = {
    "invalid_client": "Check ZOHO_CLIENT_ID, and that ZOHO_DC is where the client is registered",
    "invalid_client_secret": "Check ZOHO_CLIENT_SECRET",
    "invalid_redirect_uri": "ZOHO_REDIRECT_URI must exactly match the registered URI",
    "invalid_code": "The code expired, was already used, or the refresh token was revoked; "
    "run `iab auth login` again",
}


@dataclass(frozen=True, slots=True)
class Pkce:
    verifier: str
    challenge: str


def new_pkce() -> Pkce:
    verifier = secrets.token_urlsafe(64)[:96]
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return Pkce(verifier=verifier, challenge=challenge)


def new_state() -> str:
    return secrets.token_urlsafe(32)


def build_authorize_url(
    dc: DataCenter,
    *,
    client_id: str,
    redirect_uri: str,
    scopes: tuple[str, ...],
    state: str,
    pkce: Pkce | None,
) -> str:
    params = {
        "response_type": "code",
        "client_id": client_id,
        "scope": ",".join(scopes),
        "redirect_uri": redirect_uri,
        "access_type": "offline",
        "prompt": "consent",
        "state": state,
    }
    if pkce is not None:
        params["code_challenge"] = pkce.challenge
        params["code_challenge_method"] = "S256"
    return f"{dc.accounts_url}/oauth/v2/auth?{urlencode(params)}"


@dataclass(frozen=True, slots=True)
class AccessGrant:
    access_token: SecretStr
    api_domain: str
    expires_at: datetime


class OAuthClient:
    """Thin client for Zoho's accounts server. Never logs request or response bodies."""

    def __init__(
        self,
        *,
        dc: DataCenter,
        client_id: str,
        client_secret: SecretStr,
        redirect_uri: str,
        http: httpx.AsyncClient,
        clock: Clock = utcnow,
    ) -> None:
        self._dc = dc
        self._client_id = client_id
        self._client_secret = client_secret
        self._redirect_uri = redirect_uri
        self._http = http
        self._clock = clock

    @property
    def dc(self) -> DataCenter:
        return self._dc

    @property
    def redirect_uri(self) -> str:
        return self._redirect_uri

    async def exchange_code(
        self, code: str, *, scopes: tuple[str, ...], code_verifier: str | None
    ) -> TokenSet:
        data = {
            "grant_type": "authorization_code",
            "client_id": self._client_id,
            "client_secret": self._client_secret.get_secret_value(),
            "redirect_uri": self._redirect_uri,
            "code": code,
        }
        if code_verifier is not None:
            data["code_verifier"] = code_verifier
        payload = await self._post_token(data)
        grant = self._grant_from(payload)
        refresh = payload.get("refresh_token")
        if not isinstance(refresh, str) or not refresh:
            raise OAuthError(
                "no_refresh_token",
                "Zoho returned no refresh token; access_type=offline is required",
            )
        return TokenSet(
            access_token=grant.access_token,
            refresh_token=SecretStr(refresh),
            api_domain=grant.api_domain,
            expires_at=grant.expires_at,
            scopes=scopes,
            dc=self._dc.code,
            obtained_at=self._clock(),
        )

    async def refresh(self, refresh_token: SecretStr) -> AccessGrant:
        payload = await self._post_token(
            {
                "grant_type": "refresh_token",
                "client_id": self._client_id,
                "client_secret": self._client_secret.get_secret_value(),
                "refresh_token": refresh_token.get_secret_value(),
            }
        )
        return self._grant_from(payload)

    async def revoke(self, token: SecretStr) -> None:
        basic = base64.b64encode(
            f"{self._client_id}:{self._client_secret.get_secret_value()}".encode()
        ).decode("ascii")
        response = await self._http.post(
            f"{self._dc.accounts_url}/oauth/v2/revoke/token",
            data={"token": token.get_secret_value(), "token_type": "refresh_token"},
            headers={"Authorization": f"Basic {basic}"},
        )
        if response.status_code != httpx.codes.OK:
            raise OAuthError("revoke_failed", f"HTTP {response.status_code}")

    async def _post_token(self, data: dict[str, str]) -> dict[str, Any]:
        # Form body, never the query string: secrets must not end up in URLs or access logs.
        response = await self._http.post(f"{self._dc.accounts_url}/oauth/v2/token", data=data)
        try:
            payload = response.json()
        except ValueError:
            raise OAuthError(
                "bad_response", f"HTTP {response.status_code}, non-JSON body"
            ) from None
        if not isinstance(payload, dict):
            raise OAuthError("bad_response", "unexpected JSON shape")
        error = payload.get("error")
        if error:
            description = str(payload.get("error_description", ""))
            if "too many requests" in description.lower() or error == "Access Denied":
                raise AuthThrottled()
            raise OAuthError(str(error), _ERROR_HINTS.get(str(error), ""))
        if response.status_code != httpx.codes.OK:
            raise OAuthError("http_error", f"HTTP {response.status_code}")
        return payload

    def _grant_from(self, payload: dict[str, Any]) -> AccessGrant:
        access = payload.get("access_token")
        if not isinstance(access, str) or not access:
            raise OAuthError("bad_response", "no access_token in response")
        api_domain = str(payload.get("api_domain") or self._dc.api_domain)
        if not is_trusted_api_domain(api_domain, self._dc):
            # Defense in depth: never send tokens to a host outside the configured DC.
            raise OAuthError(
                "untrusted_api_domain",
                f"api_domain {api_domain!r} is not under {self._dc.api_host_suffix}",
            )
        expires_in = int(payload.get("expires_in", 3600))
        return AccessGrant(
            access_token=SecretStr(access),
            api_domain=api_domain.rstrip("/"),
            expires_at=self._clock() + timedelta(seconds=expires_in),
        )
