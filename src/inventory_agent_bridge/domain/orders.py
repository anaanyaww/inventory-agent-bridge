"""Sales-order queries.

All filters run server-side (verified live; see docs/zoho-api-notes.md), so search cost is one
call per page regardless of catalogue size. Line items are only in the detail endpoint.
"""

from __future__ import annotations

import json
from datetime import date
from typing import Any, Literal

from inventory_agent_bridge.domain.cache import TTLCache
from inventory_agent_bridge.domain.inventory import InventoryService
from inventory_agent_bridge.domain.models import SalesOrderDetail, SalesOrderSummary
from inventory_agent_bridge.domain.paging import Page, page_from
from inventory_agent_bridge.zoho.client import ZohoClient
from inventory_agent_bridge.zoho.errors import BadArgument, NotFound

OrderStatus = Literal["all", "draft", "confirmed"]
ORDERS_TTL_S = 120.0


class OrderService:
    def __init__(self, client: ZohoClient, cache: TTLCache, inventory: InventoryService) -> None:
        self._client = client
        self._cache = cache
        self._inventory = inventory

    async def _get(self, path: str, params: dict[str, Any] | None = None) -> tuple[Any, bool]:
        key = f"orders:{path}:{json.dumps(params or {}, sort_keys=True)}"

        async def load() -> Any:
            return await self._client.get(path, params)

        return await self._cache.get_or_load(key, load, ORDERS_TTL_S)

    async def list_orders(
        self,
        *,
        status: OrderStatus = "all",
        date_from: date | None = None,
        date_to: date | None = None,
        customer_name: str | None = None,
        salesorder_number: str | None = None,
        reference: str | None = None,
        item_sku: str | None = None,
        page: int = 1,
        per_page: int = 25,
    ) -> tuple[list[SalesOrderSummary], Page, bool]:
        # Never send `filter_by` here: live Zoho then ignores every other filter (verified).
        # `status=` combines correctly with customer, item and date filters.
        params: dict[str, Any] = {
            "sort_column": "date",
            "sort_order": "D",
            "page": page,
            "per_page": per_page,
        }
        hits = True
        if status != "all":
            params["status"] = status
        if date_from:
            params["date_start"] = date_from.isoformat()
        if date_to:
            params["date_end"] = date_to.isoformat()
        if customer_name:
            params["customer_name_contains"] = customer_name  # customer_name is exact-match
        if salesorder_number:
            params["salesorder_number"] = salesorder_number
        if reference:
            params["reference_number"] = reference
        if item_sku:
            params["item_id"], hits = await self._inventory.item_id_for_sku(item_sku)
        payload, hit = await self._get("/salesorders", params)
        orders = [SalesOrderSummary.from_zoho(r) for r in payload.get("salesorders", [])]
        return orders, page_from(payload, page, per_page), hits and hit

    async def get_order(
        self, *, salesorder_id: str | None = None, salesorder_number: str | None = None
    ) -> tuple[SalesOrderDetail, bool]:
        hits = True
        if salesorder_id is None:
            if not salesorder_number:
                raise BadArgument("Pass either salesorder_id or salesorder_number.")
            found, _, hits = await self.list_orders(salesorder_number=salesorder_number, per_page=1)
            if not found:
                raise NotFound(404, None, f"No sales order numbered {salesorder_number!r}")
            salesorder_id = found[0].salesorder_id
        payload, hit = await self._get(f"/salesorders/{salesorder_id}")
        return SalesOrderDetail.from_zoho(payload["salesorder"]), hits and hit
