"""Auth errors. Messages are safe to show to users and agents: they never contain secrets."""

from __future__ import annotations


class AuthError(Exception):
    """Base class for authentication problems."""


class AuthRequired(AuthError):
    """No usable token: the user must run `iab auth login`."""


class OAuthError(AuthError):
    """Zoho's OAuth server returned an error (e.g. invalid_code, invalid_client)."""

    def __init__(self, error: str, hint: str = "") -> None:
        self.error = error
        self.hint = hint
        super().__init__(f"Zoho OAuth error: {error}" + (f". {hint}" if hint else ""))


class AuthThrottled(AuthError):
    """Zoho allows 10 access-token requests per 10 minutes; we hit that limit."""

    def __init__(self, retry_after_s: int = 600) -> None:
        self.retry_after_s = retry_after_s
        super().__init__(
            f"Zoho is throttling access-token requests; retry in about {retry_after_s // 60} min."
        )


class DataCenterMismatch(AuthError):
    """The org lives in a different Zoho data center than ZOHO_DC says."""

    def __init__(self, configured: str, detected: str) -> None:
        self.configured = configured
        self.detected = detected
        super().__init__(
            f"Your Zoho account is in the '{detected}' data center but ZOHO_DC={configured}. "
            f"Set ZOHO_DC={detected} in .env and register the OAuth client in that DC's "
            "API console."
        )


class LoginTimeout(AuthError):
    """The browser never came back to the local callback URL."""
