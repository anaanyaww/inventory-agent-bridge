"""Typed Zoho errors. Each maps to one agent-facing error code in the MCP envelope."""

from __future__ import annotations


class ZohoError(Exception):
    """Base class. `agent_code` is the stable code tools return to the agent."""

    agent_code = "upstream_error"
    hint = "Zoho returned an unexpected error; try again later or report it to a human."


class RateLimited(ZohoError):
    """Our own limiter (or Zoho) says wait. Never sleeps long: the agent gets the wait time."""

    agent_code = "rate_limited"
    hint = "Wait retry_after_s seconds before calling again, or answer with what you have."

    def __init__(self, retry_after_s: float, reason: str) -> None:
        self.retry_after_s = max(1, round(retry_after_s))
        self.reason = reason
        super().__init__(f"Rate limited ({reason}); retry in {self.retry_after_s}s.")


class DailyQuotaExhausted(RateLimited):
    agent_code = "daily_quota_exhausted"
    hint = "The daily Zoho API budget is used up. Tell the user; do not retry today."


class BadArgument(ZohoError):
    """The agent passed arguments the connector cannot use (checked before any API call)."""

    agent_code = "invalid_argument"
    hint = "Fix the arguments as the message says and call again."


class WriteNotAllowed(ZohoError):
    agent_code = "invalid_argument"
    hint = "This connector does not perform that write."


class ZohoApiError(ZohoError):
    def __init__(self, status: int, code: int | None, message: str) -> None:
        self.status = status
        self.code = code
        self.detail = message
        super().__init__(f"Zoho API error (HTTP {status}, code {code}): {message}")


class UpstreamError(ZohoApiError):
    """Zoho was unreachable, timed out, or returned 5xx after retries."""


class NotFound(ZohoApiError):
    agent_code = "not_found"
    hint = "Check the id, or search instead of guessing ids."


class InvalidRequest(ZohoApiError):
    agent_code = "invalid_argument"
    hint = "Zoho rejected the request parameters."
