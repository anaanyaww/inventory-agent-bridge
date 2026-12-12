"""Runs every tool call the same way: budget check, deadline, metering, error envelope, log line.

Agents never see stack traces or raw Zoho errors: they get `{"error": {code, message, hint}}`
with `is_error=True`, where `code` is a small stable vocabulary they can act on.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, TypeVar

from mcp.types import CallToolResult, ContentBlock, TextContent
from pydantic import BaseModel

from inventory_agent_bridge.auth.errors import AuthError
from inventory_agent_bridge.surface.schemas import ErrorBody, ErrorResult, Meta
from inventory_agent_bridge.zoho.client import count_calls
from inventory_agent_bridge.zoho.errors import RateLimited, ZohoApiError, ZohoError
from inventory_agent_bridge.zoho.governor import RateGovernor

log = logging.getLogger("inventory_agent_bridge.tools")

M = TypeVar("M", bound=BaseModel)


@dataclass
class SessionBudget:
    """Caps one agent session (one stdio process) so a looping agent can't drain the quota."""

    max_tool_calls: int = 40
    max_zoho_calls: int = 60
    tool_calls: int = 0
    zoho_calls: int = 0


def _json_text(data: dict[str, Any]) -> list[ContentBlock]:
    text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    return [TextContent(type="text", text=text)]


def error_result(
    code: str, message: str, hint: str, retry_after_s: int | None = None
) -> CallToolResult:
    body = ErrorResult(
        error=ErrorBody(code=code, message=message, hint=hint, retry_after_s=retry_after_s)
    )
    data = body.model_dump(mode="json", exclude_none=True)
    return CallToolResult(content=_json_text(data), structured_content=data, is_error=True)


class ToolRunner:
    def __init__(
        self,
        governor: RateGovernor,
        budget: SessionBudget | None = None,
        deadline_s: float = 45.0,
    ) -> None:
        self.governor = governor
        self.budget = budget or SessionBudget()
        self._deadline_s = deadline_s

    def meta(self, *, zoho_calls: int, cache_hit: bool, started: float) -> Meta:
        snap = self.governor.snapshot()
        return Meta(
            zoho_calls=zoho_calls,
            cache_hit=cache_hit,
            quota_day_remaining=snap.day_remaining,
            quota_minute_remaining=snap.minute_remaining,
            duration_ms=round((time.monotonic() - started) * 1000),
        )

    async def run(self, tool: str, body: Callable[[], Awaitable[tuple[M, bool]]]) -> CallToolResult:
        """`body` returns (result_model_with_placeholder_meta, cache_hit)."""
        started = time.monotonic()
        budget = self.budget
        if budget.tool_calls >= budget.max_tool_calls or budget.zoho_calls >= budget.max_zoho_calls:
            self._log(tool, started, 0, False, "session_budget_exceeded")
            return error_result(
                "session_budget_exceeded",
                f"This session used its budget ({budget.tool_calls} tool calls, "
                f"{budget.zoho_calls} Zoho calls).",
                "Summarise what you have found so far and stop calling tools.",
            )
        budget.tool_calls += 1

        with count_calls() as calls:
            try:
                async with asyncio.timeout(self._deadline_s):
                    model, cache_hit = await body()
            except ZohoError as exc:
                return self._fail(tool, started, calls[0], exc)
            except AuthError as exc:
                budget.zoho_calls += calls[0]
                self._log(tool, started, calls[0], False, "auth_required")
                return error_result(
                    "auth_required",
                    str(exc),
                    "The connector is not signed in to Zoho. Tell the user; a human must run "
                    "`uv run iab auth login`. Do not retry.",
                )
            except TimeoutError:
                budget.zoho_calls += calls[0]
                self._log(tool, started, calls[0], False, "upstream_error")
                return error_result(
                    "upstream_error",
                    f"The tool did not finish within {self._deadline_s:.0f}s.",
                    "Try a narrower query, or answer with what you have.",
                )
            except Exception:
                budget.zoho_calls += calls[0]
                log.exception("tool_crashed", extra={"tool": tool})
                return error_result(
                    "internal_error",
                    "The connector hit an unexpected error.",
                    "Do not retry the same call; report the problem to a human.",
                )

        budget.zoho_calls += calls[0]
        meta = self.meta(zoho_calls=calls[0], cache_hit=cache_hit, started=started)
        result = model.model_copy(update={"meta": meta})
        data = result.model_dump(mode="json")
        self._log(tool, started, calls[0], cache_hit, "ok", meta)
        return CallToolResult(content=_json_text(data), structured_content=data)

    def _fail(self, tool: str, started: float, calls: int, exc: ZohoError) -> CallToolResult:
        self.budget.zoho_calls += calls
        message = exc.detail if isinstance(exc, ZohoApiError) and exc.detail else str(exc)
        retry = exc.retry_after_s if isinstance(exc, RateLimited) else None
        self._log(tool, started, calls, False, exc.agent_code)
        return error_result(exc.agent_code, message, exc.hint, retry)

    def _log(
        self,
        tool: str,
        started: float,
        calls: int,
        cache_hit: bool,
        outcome: str,
        meta: Meta | None = None,
    ) -> None:
        snap = meta or self.meta(zoho_calls=calls, cache_hit=cache_hit, started=started)
        log.info(
            "tool_call",
            extra={
                "tool": tool,
                "outcome": outcome,
                "duration_ms": snap.duration_ms,
                "zoho_calls": calls,
                "cache_hit": cache_hit,
                "quota_day_remaining": snap.quota_day_remaining,
                "quota_minute_remaining": snap.quota_minute_remaining,
                "session_tool_calls": self.budget.tool_calls,
            },
        )
