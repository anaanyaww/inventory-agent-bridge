import socket
import threading
import urllib.error
import urllib.request
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import respx
from pydantic import SecretStr

from inventory_agent_bridge.auth.datacenters import get_datacenter
from inventory_agent_bridge.auth.errors import DataCenterMismatch, LoginTimeout, OAuthError
from inventory_agent_bridge.auth.login import interactive_login, validate_callback
from inventory_agent_bridge.auth.loopback import (
    CallbackResult,
    LoopbackReceiver,
    parse_redirect_uri,
)
from inventory_agent_bridge.auth.oauth import OAuthClient
from inventory_agent_bridge.auth.tokens import MemoryTokenStore
from inventory_agent_bridge.config import ConfigError
from tests.conftest import ACCOUNTS, FakeClock, make_tokens


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _get(url: str) -> int:
    try:
        with urllib.request.urlopen(url, timeout=5) as resp:  # noqa: S310 - loopback test URL
            return int(resp.status)
    except urllib.error.HTTPError as exc:
        return exc.code


# ---------------------------------------------------------------- redirect URI parsing


@pytest.mark.parametrize(
    "uri",
    ["https://localhost:8765/cb", "http://example.com:8765/cb", "http://localhost/cb"],
)
def test_bad_redirect_uris_are_rejected(uri: str) -> None:
    with pytest.raises(ConfigError):
        parse_redirect_uri(uri)


def test_redirect_uri_parsed() -> None:
    target = parse_redirect_uri("http://127.0.0.1:9999/oauth/callback")
    assert (target.host, target.port, target.path) == ("127.0.0.1", 9999, "/oauth/callback")


# ---------------------------------------------------------------- loopback receiver


def test_receiver_captures_params_and_ignores_other_paths() -> None:
    port = _free_port()
    with LoopbackReceiver(f"http://localhost:{port}/oauth/callback") as rx:
        assert _get(f"http://127.0.0.1:{port}/favicon.ico") == 404
        assert _get(f"http://127.0.0.1:{port}/oauth/callback?code=c1&state=s") == 200
        result = rx.wait(2)
        # a second hit after completion is refused
        assert _get(f"http://127.0.0.1:{port}/oauth/callback?code=c2&state=s") == 404
    assert result.get("code") == "c1"


def test_receiver_times_out() -> None:
    with (
        LoopbackReceiver(f"http://127.0.0.1:{_free_port()}/cb") as rx,
        pytest.raises(LoginTimeout),
    ):
        rx.wait(0.1)


def test_busy_port_gives_config_error() -> None:
    with socket.socket() as blocker:
        blocker.bind(("127.0.0.1", 0))
        blocker.listen()
        port = blocker.getsockname()[1]
        with (
            pytest.raises(ConfigError, match="busy"),
            LoopbackReceiver(f"http://127.0.0.1:{port}/cb"),
        ):
            pass  # pragma: no cover


# ---------------------------------------------------------------- callback validation


def _cb(**params: str) -> CallbackResult:
    return CallbackResult(params=params)


def test_validate_callback_happy_path() -> None:
    code = validate_callback(
        _cb(code="c", state="s", location="in", **{"accounts-server": "https://accounts.zoho.in"}),
        expected_state="s",
        configured_dc="in",
    )
    assert code == "c"


@pytest.mark.parametrize(
    ("params", "error"),
    [
        ({"error": "access_denied", "state": "s"}, "access_denied"),
        ({"code": "c", "state": "evil"}, "state_mismatch"),
        ({"code": "c"}, "state_mismatch"),
        ({"state": "s"}, "missing_code"),
    ],
)
def test_validate_callback_errors(params: dict[str, str], error: str) -> None:
    with pytest.raises(OAuthError, match=error):
        validate_callback(_cb(**params), expected_state="s", configured_dc="in")


def test_validate_callback_dc_mismatch_explains_fix() -> None:
    with pytest.raises(DataCenterMismatch, match="ZOHO_DC=com"):
        validate_callback(
            _cb(code="c", state="s", location="us"), expected_state="s", configured_dc="in"
        )


# ---------------------------------------------------------------- full login flow


@respx.mock
async def test_interactive_login_end_to_end(
    http: httpx.AsyncClient, token_store: MemoryTokenStore, clock: FakeClock
) -> None:
    port = _free_port()
    redirect = f"http://localhost:{port}/oauth/callback"
    oauth = OAuthClient(
        dc=get_datacenter("in"),
        client_id="1000.TESTCLIENT",
        client_secret=SecretStr("test-secret"),
        redirect_uri=redirect,
        http=http,
        clock=clock,
    )
    token_route = respx.post(f"{ACCOUNTS}/oauth/v2/token").respond(
        json={
            "access_token": "new-access",
            "refresh_token": "new-refresh",
            "api_domain": "https://www.zohoapis.in",
            "expires_in": 3600,
        }
    )
    revoke_route = respx.post(f"{ACCOUNTS}/oauth/v2/revoke/token").respond(200)
    token_store.save("k", make_tokens(clock))  # an older login exists

    def fake_browser(url: str) -> None:
        state = parse_qs(urlsplit(url).query)["state"][0]
        callback = f"http://127.0.0.1:{port}/oauth/callback?code=abc&state={state}&location=in"
        threading.Thread(target=_get, args=(callback,), daemon=True).start()

    notes: list[str] = []
    tokens = await interactive_login(
        oauth=oauth,
        store=token_store,
        key="k",
        profile="runtime",
        client_id="1000.TESTCLIENT",
        use_pkce=True,
        open_browser=fake_browser,
        notify=notes.append,
        timeout_s=5,
    )
    assert tokens.refresh_token.get_secret_value() == "new-refresh"
    form = parse_qs(token_route.calls.last.request.content.decode())
    assert form["code"] == ["abc"]
    assert form["redirect_uri"] == [redirect]
    assert "code_verifier" in form
    # the replaced refresh token was revoked, so tokens don't pile up at Zoho
    assert parse_qs(revoke_route.calls.last.request.content.decode())["token"] == ["refresh-1"]
    stored = token_store.load("k")
    assert stored is not None
    assert stored.access_token.get_secret_value() == "new-access"
    assert "accounts.zoho.in/oauth/v2/auth" in notes[0]
