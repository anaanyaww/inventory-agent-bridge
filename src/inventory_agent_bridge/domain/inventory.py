"""Item and stock queries."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Literal

from inventory_agent_bridge.domain.cache import TTLCache
from inventory_agent_bridge.domain.models import ItemDetail, ItemSummary, LowStockRow
from inventory_agent_bridge.domain.paging import Page, page_from
from inventory_agent_bridge.zoho.client import ZohoClient
from inventory_agent_bridge.zoho.errors import BadArgument, NotFound

ItemStatus = Literal["active", "inactive", "all"]
ItemSort = Literal["name", "stock_on_hand", "reorder_level"]
SortOrder = Literal["asc", "desc"]

ITEMS_TTL_S = 60.0
LOW_STOCK_MAX_PAGES = 5  # 1000 items; beyond that the report says it is incomplete


@dataclass(frozen=True, slots=True)
class LowStockReport:
    rows: list[LowStockRow]
    scanned_items: int
    complete: bool
    cache_hit: bool


class InventoryService:
    def __init__(self, client: ZohoClient, cache: TTLCache) -> None:
        self._client = client
        self._cache = cache

    async def _get(self, path: str, params: dict[str, Any] | None = None) -> tuple[Any, bool]:
        key = f"items:{path}:{json.dumps(params or {}, sort_keys=True)}"

        async def load() -> Any:
            return await self._client.get(path, params)

        return await self._cache.get_or_load(key, load, ITEMS_TTL_S)

    async def list_items(
        self,
        *,
        status: ItemStatus = "active",
        sort_by: ItemSort = "name",
        order: SortOrder = "asc",
        page: int = 1,
        per_page: int = 25,
    ) -> tuple[list[ItemSummary], Page, bool]:
        params = {
            "filter_by": f"Status.{status.capitalize()}",
            "sort_column": sort_by,
            "sort_order": "A" if order == "asc" else "D",
            "page": page,
            "per_page": per_page,
        }
        payload, hit = await self._get("/items", params)
        items = [ItemSummary.from_zoho(r) for r in payload.get("items", [])]
        return items, page_from(payload, page, per_page), hit

    async def search_items(
        self,
        query: str,
        *,
        exact_sku: bool = False,
        page: int = 1,
        per_page: int = 25,
    ) -> tuple[list[ItemSummary], Page, bool]:
        params: dict[str, Any] = {"page": page, "per_page": per_page}
        params["sku" if exact_sku else "search_text"] = query
        payload, hit = await self._get("/items", params)
        items = [ItemSummary.from_zoho(r) for r in payload.get("items", [])]
        if not items and not exact_sku and page == 1 and len(query) > 3 and query[-1] in "sS":
            # Zoho's search is a plain substring match: "Khadi Caps" misses "Khadi Cap".
            # Small models often give up after one empty search, so retry the singular once.
            params["search_text"] = query[:-1]
            payload, hit2 = await self._get("/items", params)
            items = [ItemSummary.from_zoho(r) for r in payload.get("items", [])]
            hit = hit and hit2
        return items, page_from(payload, page, per_page), hit

    async def item_id_for_sku(self, sku: str) -> tuple[str, bool]:
        items, _, hit = await self.search_items(sku, exact_sku=True, per_page=1)
        if not items:
            raise NotFound(404, None, f"No item with SKU {sku!r}")
        return items[0].item_id, hit

    async def resolve_item(self, item: str) -> tuple[str, str, bool]:
        """Resolve an exact SKU, else a unique name match, to (item_id, sku, cache_hit).

        Agents often have a product name rather than a SKU; guessing between several matches
        would silently answer about the wrong item, so ambiguity is an error listing candidates.
        """
        exact, _, hit = await self.search_items(item, exact_sku=True, per_page=1)
        if exact:
            return exact[0].item_id, exact[0].sku, hit
        matches, _, hit2 = await self.search_items(item, per_page=10)
        if len(matches) == 1:
            return matches[0].item_id, matches[0].sku, hit and hit2
        if not matches:
            raise NotFound(404, None, f"No item matches {item!r}")
        names = ", ".join(f"{m.sku} ({m.name})" for m in matches[:5])
        raise BadArgument(f"{item!r} matches several items: {names}. Pass one SKU.")

    async def resolve_id(self, *, item_id: str | None, sku: str | None) -> tuple[str, bool]:
        """item_id, sku, or both. Agents often send both; accept them if they agree."""
        if sku is None:
            if item_id is None:
                raise BadArgument("Pass item_id or sku.")
            return item_id, True
        found, hit = await self.item_id_for_sku(sku)
        if item_id is not None and item_id != found:
            raise BadArgument(f"item_id {item_id} and sku {sku!r} refer to different items.")
        return found, hit

    async def get_item(
        self, *, item_id: str | None = None, sku: str | None = None
    ) -> tuple[ItemDetail, bool]:
        resolved, hits = await self.resolve_id(item_id=item_id, sku=sku)
        payload, hit = await self._get(f"/items/{resolved}")
        return ItemDetail.from_zoho(payload["item"]), hits and hit

    async def low_stock_report(self, *, limit: int = 20) -> LowStockReport:
        """Items whose available_for_sale is at or below reorder_level.

        Zoho's own `filter_by=Status.Lowstock` compares on-hand stock and ignores units already
        committed to confirmed orders, so we scan the active catalogue and apply the stricter rule.
        """
        rows: list[LowStockRow] = []
        scanned = 0
        all_hit = True
        complete = False
        for page in range(1, LOW_STOCK_MAX_PAGES + 1):
            payload, hit = await self._get(
                "/items", {"filter_by": "Status.Active", "page": page, "per_page": 200}
            )
            all_hit = all_hit and hit
            for raw in payload.get("items", []):
                scanned += 1
                item = ItemSummary.from_zoho(raw)
                if item.below_reorder_level:
                    rows.append(
                        LowStockRow(
                            item_id=item.item_id,
                            sku=item.sku,
                            name=item.name,
                            stock_on_hand=item.stock_on_hand,
                            committed=item.committed,
                            available_for_sale=item.available_for_sale,
                            reorder_level=item.reorder_level,
                            shortfall=item.reorder_level - item.available_for_sale,
                        )
                    )
            if not payload.get("page_context", {}).get("has_more_page"):
                complete = True
                break
        rows.sort(key=lambda r: (-r.shortfall, r.sku))
        return LowStockReport(rows[:limit], scanned, complete, all_hit)

    def invalidate(self) -> None:
        self._cache.invalidate("items:")
