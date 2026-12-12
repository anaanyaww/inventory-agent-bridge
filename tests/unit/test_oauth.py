import base64
import hashlib
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import respx
from pydantic import SecretStr

from inventory_agent_bridge.auth.datacenters import get_datacenter
from inventory_agent_bridge.auth.errors import AuthThrottled, OAuthError
from inventory_agent_bridge.auth.oauth import (
    RUNTIME_SCOPES,
    SEED_SCOPES,
    OAuthClient,
    build_authorize_url,
    new_pkce,
)
from tests.conftest import ACCOUNTS, FakeClock

TOKEN_URL = f"{ACCOUNTS}/oauth/v2/token"


def test_authorize_url_has_offline_consent_state_and_pkce() -> None:
    pkce = new_pkce()
    url = build_authorize_url(
        get_datacenter("in"),
        client_id="cid",
        redirect_uri="http://localhost:8765/oauth/callback",
        scopes=RUNTIME_SCOPES,
        state="st",
        pkce=pkce,
    )
    parts = urlsplit(url)
    assert f"{parts.scheme}://{parts.netloc}{parts.path}" == f"{ACCOUNTS}/oauth/v2/auth"
    q = {k: v[0] for k, v in parse_qs(parts.query).items()}
    assert q["access_type"] == "offline"
    assert q["prompt"] == "consent"
    assert q["state"] == "st"
    assert q["scope"] == ",".join(RUNTIME_SCOPES)
    assert q["code_challenge_method"] == "S256"
    expected = base64.urlsafe_b64encode(hashlib.sha256(pkce.verifier.encode()).digest())
    assert q["code_challenge"] == expected.rstrip(b"=").decode()


def test_runtime_scopes_are_least_privilege() -> None:
    assert not any("DELETE" in s or ("CREATE" in s and "adjust" not in s) for s in RUNTIME_SCOPES)
    assert "ZohoInventory.salesorders.CREATE" in SEED_SCOPES
    assert "ZohoInventory.salesorders.CREATE" not in RUNTIME_SCOPES
    assert not any("FullAccess" in s for s in SEED_SCOPES)


@respx.mock
async def test_exchange_code_posts_form_body_and_builds_tokens(
    oauth: OAuthClient, clock: FakeClock
) -> None:
    route = respx.post(TOKEN_URL).respond(
        json={
            "access_token": "a1",
            "refresh_token": "r1",
            "api_domain": "https://www.zohoapis.in",
            "token_type": "Bearer",
            "expires_in": 3600,
        }
    )
    tokens = await oauth.exchange_code("the-code", scopes=RUNTIME_SCOPES, code_verifier="v")
    request = route.calls.last.request
    assert request.url.query == b""  # secrets are never in the URL
    form = parse_qs(request.content.decode())
    assert form["grant_type"] == ["authorization_code"]
    assert form["code"] == ["the-code"]
    assert form["code_verifier"] == ["v"]
    assert tokens.refresh_token.get_secret_value() == "r1"
    assert tokens.expires_at == clock() + __import__("datetime").timedelta(hours=1)
    assert tokens.dc == "in"


@respx.mock
async def test_exchange_without_refresh_token_fails(oauth: OAuthClient) -> None:
    respx.post(TOKEN_URL).respond(json={"access_token": "a1", "expires_in": 3600})
    with pytest.raises(OAuthError, match="no_refresh_token"):
        await oauth.exchange_code("c", scopes=RUNTIME_SCOPES, code_verifier=None)


@respx.mock
async def test_error_in_200_body_is_mapped_with_hint(oauth: OAuthClient) -> None:
    respx.post(TOKEN_URL).respond(200, json={"error": "invalid_code"})
    with pytest.raises(OAuthError, match="iab auth login") as exc:
        await oauth.refresh(SecretStr("r"))
    assert exc.value.error == "invalid_code"


@respx.mock
async def test_refresh_throttle_is_detected(oauth: OAuthClient) -> None:
    respx.post(TOKEN_URL).respond(
        400,
        json={
            "error": "Access Denied",
            "error_description": "You have made too many requests continuously.",
        },
    )
    with pytest.raises(AuthThrottled):
        await oauth.refresh(SecretStr("r"))


@respx.mock
async def test_untrusted_api_domain_is_rejected(oauth: OAuthClient) -> None:
    respx.post(TOKEN_URL).respond(
        json={"access_token": "a", "api_domain": "https://evil.example", "expires_in": 3600}
    )
    with pytest.raises(OAuthError, match="untrusted_api_domain"):
        await oauth.refresh(SecretStr("r"))


@respx.mock
async def test_non_json_response(oauth: OAuthClient) -> None:
    respx.post(TOKEN_URL).respond(502, text="<html>bad gateway</html>")
    with pytest.raises(OAuthError, match="bad_response"):
        await oauth.refresh(SecretStr("r"))


@respx.mock
async def test_revoke_uses_basic_auth_and_body(oauth: OAuthClient) -> None:
    route = respx.post(f"{ACCOUNTS}/oauth/v2/revoke/token").respond(200)
    await oauth.revoke(SecretStr("r1"))
    request = route.calls.last.request
    expected = base64.b64encode(b"1000.TESTCLIENT:test-secret").decode()
    assert request.headers["Authorization"] == f"Basic {expected}"
    assert parse_qs(request.content.decode()) == {
        "token": ["r1"],
        "token_type": ["refresh_token"],
    }


@respx.mock
async def test_revoke_failure_raises(oauth: OAuthClient) -> None:
    respx.post(f"{ACCOUNTS}/oauth/v2/revoke/token").respond(400)
    with pytest.raises(OAuthError, match="revoke_failed"):
        await oauth.revoke(SecretStr("r1"))


async def test_http_client_fixture_is_async(http: httpx.AsyncClient) -> None:
    assert not http.is_closed
