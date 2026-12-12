"""One-shot local HTTP server that receives the OAuth redirect.

Binds only to loopback addresses, answers a single path, and never logs the query string
(it carries the authorization code).
"""

from __future__ import annotations

import socket
import threading
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import TracebackType
from urllib.parse import parse_qsl, urlsplit

from inventory_agent_bridge.auth.errors import LoginTimeout
from inventory_agent_bridge.config import ConfigError

_PAGE = (
    "<!doctype html><meta charset=utf-8><title>inventory-agent-bridge</title>"
    "<body style='font-family:system-ui;margin:3rem'><h2>{title}</h2><p>{body}</p></body>"
)


@dataclass(frozen=True, slots=True)
class RedirectTarget:
    host: str
    port: int
    path: str


def parse_redirect_uri(uri: str) -> RedirectTarget:
    parts = urlsplit(uri)
    if parts.scheme != "http" or parts.hostname not in {"localhost", "127.0.0.1"}:
        raise ConfigError(
            "ZOHO_REDIRECT_URI must be http://localhost:<port>/<path> (or 127.0.0.1) "
            "for the local login flow."
        )
    if parts.port is None:
        raise ConfigError("ZOHO_REDIRECT_URI must include an explicit port, e.g. :8765.")
    return RedirectTarget(host=parts.hostname, port=parts.port, path=parts.path or "/")


@dataclass(frozen=True, slots=True)
class CallbackResult:
    params: dict[str, str]

    def get(self, name: str) -> str | None:
        return self.params.get(name)


class _IPv6Server(HTTPServer):
    address_family = socket.AF_INET6


class LoopbackReceiver:
    """Context manager: start servers, `wait()` for the redirect, shut down on exit."""

    def __init__(self, redirect_uri: str) -> None:
        self._target = parse_redirect_uri(redirect_uri)
        self._event = threading.Event()
        self._result: CallbackResult | None = None
        self._servers: list[HTTPServer] = []

    def __enter__(self) -> LoopbackReceiver:
        handler = self._make_handler()
        addresses: list[tuple[type[HTTPServer], str]] = [(HTTPServer, "127.0.0.1")]
        if self._target.host == "localhost":
            addresses.append((_IPv6Server, "::1"))  # browsers may resolve localhost to ::1 first
        for server_cls, address in addresses:
            try:
                server = server_cls((address, self._target.port), handler)
            except OSError as exc:
                if address == "127.0.0.1":
                    self.__exit__(None, None, None)
                    raise ConfigError(
                        f"Port {self._target.port} is busy; free it or change ZOHO_REDIRECT_URI "
                        "(and the URI registered in the Zoho console)."
                    ) from exc
                continue  # IPv6 loopback unavailable: IPv4 is enough
            self._servers.append(server)
            threading.Thread(target=server.serve_forever, daemon=True).start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        for server in self._servers:
            server.shutdown()
            server.server_close()
        self._servers.clear()

    def wait(self, timeout_s: float) -> CallbackResult:
        if not self._event.wait(timeout_s) or self._result is None:
            raise LoginTimeout(f"No OAuth redirect received within {int(timeout_s)}s.")
        return self._result

    def _make_handler(self) -> type[BaseHTTPRequestHandler]:
        receiver = self

        class Handler(BaseHTTPRequestHandler):
            server_version = "iab-login"

            def do_GET(self) -> None:
                parts = urlsplit(self.path)
                if parts.path != receiver._target.path or receiver._event.is_set():
                    self._reply(404, "Not found", "This URL is not the login callback.")
                    return
                params = dict(parse_qsl(parts.query, keep_blank_values=True))
                receiver._result = CallbackResult(params=params)
                receiver._event.set()
                if "error" in params:
                    self._reply(400, "Login failed", "Zoho returned an error. See the terminal.")
                else:
                    self._reply(
                        200, "Signed in", "You can close this tab and return to the terminal."
                    )

            def _reply(self, status: int, title: str, body: str) -> None:
                content = _PAGE.format(title=title, body=body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)

            def log_message(self, format: str, *args: object) -> None:
                return  # the default handler would print the URL, including the code

        return Handler
