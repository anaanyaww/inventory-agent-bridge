"""Tool output schemas (also exported to docs/tools.json)."""

from __future__ import annotations

from pydantic import BaseModel, Field

from inventory_agent_bridge.domain.changes import ProposalView
from inventory_agent_bridge.domain.models import (
    ItemDetail,
    ItemSummary,
    LowStockRow,
    SalesOrderDetail,
    SalesOrderSummary,
)
from inventory_agent_bridge.domain.paging import Page


class Meta(BaseModel):
    """Cost and freshness of this answer, so agents and operators can reason about quota."""

    zoho_calls: int = Field(0, description="Zoho API calls this tool call made (0 = cache).")
    cache_hit: bool = False
    quota_day_remaining: int = Field(0, description="Calls left in the rolling 24h budget.")
    quota_minute_remaining: int = 0
    duration_ms: int = 0


class ErrorBody(BaseModel):
    code: str = Field(
        description="rate_limited | daily_quota_exhausted | auth_required | not_found | "
        "invalid_argument | upstream_error | session_budget_exceeded | internal_error"
    )
    message: str
    hint: str
    retry_after_s: int | None = None


class ErrorResult(BaseModel):
    error: ErrorBody


class ItemListResult(BaseModel):
    items: list[ItemSummary]
    page: Page
    meta: Meta = Field(default_factory=Meta)


class ItemResult(BaseModel):
    item: ItemDetail
    meta: Meta = Field(default_factory=Meta)


class LowStockResult(BaseModel):
    basis: str = Field(
        "available_for_sale <= reorder_level (reorder_level > 0); available_for_sale already "
        "excludes units committed to confirmed orders"
    )
    rows: list[LowStockRow]
    scanned_items: int
    complete: bool = Field(description="False if the catalogue was too large to scan fully.")
    meta: Meta = Field(default_factory=Meta)


class SalesOrderListResult(BaseModel):
    salesorders: list[SalesOrderSummary]
    page: Page
    meta: Meta = Field(default_factory=Meta)


class SalesOrderResult(BaseModel):
    salesorder: SalesOrderDetail
    meta: Meta = Field(default_factory=Meta)


class QuotaInfo(BaseModel):
    minute_used: int
    minute_limit: int
    day_used: int
    day_budget: int
    cooldown_reason: str | None
    cooldown_remaining_s: int


class SessionInfo(BaseModel):
    tool_calls: int
    tool_call_limit: int
    zoho_calls: int
    zoho_call_limit: int


class StatusResult(BaseModel):
    connected: bool
    organization_id: str | None
    data_center: str
    token_valid_for_min: int | None = Field(description="Access token lifetime left; refreshes.")
    toolset: str
    quota: QuotaInfo
    session: SessionInfo
    cache_entries: int
    meta: Meta = Field(default_factory=Meta)


class ProposalResult(BaseModel):
    proposal: ProposalView
    next_step: str
    meta: Meta = Field(default_factory=Meta)


class ExecuteResult(BaseModel):
    proposal: ProposalView
    already_executed: bool = Field(description="True if this proposal had been executed before.")
    meta: Meta = Field(default_factory=Meta)
