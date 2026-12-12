"""Pagination info returned to agents, so they know when there is more."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class Page(BaseModel):
    page: int
    per_page: int
    has_more: bool
    next_page: int | None = Field(description="Pass as `page` to get the next page; null if none.")


def page_from(payload: dict[str, Any], page: int, per_page: int) -> Page:
    has_more = bool(payload.get("page_context", {}).get("has_more_page", False))
    return Page(
        page=page, per_page=per_page, has_more=has_more, next_page=page + 1 if has_more else None
    )
