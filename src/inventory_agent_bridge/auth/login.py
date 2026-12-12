"""Interactive authorization-code login through the browser and a loopback callback."""

from __future__ import annotations

import asyncio
import hmac
import logging
from collections.abc import Callable

from inventory_agent_bridge.auth.datacenters import detect_datacenter
from inventory_agent_bridge.auth.errors import DataCenterMismatch, OAuthError
from inventory_agent_bridge.auth.loopback import CallbackResult, LoopbackReceiver
from inventory_agent_bridge.auth.oauth import (
    SCOPES,
    OAuthClient,
    build_authorize_url,
    new_pkce,
    new_state,
)
from inventory_agent_bridge.auth.tokens import Profile, TokenSet, TokenStore

log = logging.getLogger(__name__)


def validate_callback(result: CallbackResult, *, expected_state: str, configured_dc: str) -> str:
    """Check the redirect and return the authorization code."""
    if error := result.get("error"):
        raise OAuthError(error, "Zoho reported an error on the consent screen")
    returned_state = result.get("state") or ""
    if not hmac.compare_digest(returned_state, expected_state):
        raise OAuthError("state_mismatch", "The redirect did not come from this login attempt")
    detected = detect_datacenter(result.get("location"), result.get("accounts-server"))
    if detected is not None and detected.code != configured_dc:
        raise DataCenterMismatch(configured=configured_dc, detected=detected.code)
    code = result.get("code")
    if not code:
        raise OAuthError("missing_code", "The redirect carried no authorization code")
    return code


async def interactive_login(
    *,
    oauth: OAuthClient,
    store: TokenStore,
    key: str,
    profile: Profile,
    client_id: str,
    use_pkce: bool,
    open_browser: Callable[[str], object],
    notify: Callable[[str], None],
    timeout_s: float = 180.0,
) -> TokenSet:
    scopes = SCOPES[profile]
    redirect_uri = oauth.redirect_uri
    state = new_state()
    pkce = new_pkce() if use_pkce else None
    url = build_authorize_url(
        oauth.dc,
        client_id=client_id,
        redirect_uri=redirect_uri,
        scopes=scopes,
        state=state,
        pkce=pkce,
    )
    with LoopbackReceiver(redirect_uri) as receiver:
        notify("Opening Zoho's consent page in your browser. If it doesn't open, visit:\n" + url)
        open_browser(url)
        result = await asyncio.to_thread(receiver.wait, timeout_s)

    code = validate_callback(result, expected_state=state, configured_dc=oauth.dc.code)
    # Exchange immediately: Zoho codes expire within a minute or two and are single use.
    tokens = await oauth.exchange_code(
        code, scopes=scopes, code_verifier=pkce.verifier if pkce else None
    )

    previous = store.load(key)
    store.save(key, tokens)
    if previous is not None and (
        previous.refresh_token.get_secret_value() != tokens.refresh_token.get_secret_value()
    ):
        # Zoho keeps at most 20 refresh tokens per user and silently drops the oldest,
        # so revoke the one we are replacing instead of letting them pile up.
        try:
            await oauth.revoke(previous.refresh_token)
        except Exception:  # best effort: the new token is already stored
            log.warning("could not revoke the previous refresh token", exc_info=False)
    return tokens
