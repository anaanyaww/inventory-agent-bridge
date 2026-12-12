"""Probe live Zoho Inventory behaviour the docs leave unclear, and save sanitized fixtures.

Answers (written to docs/zoho-api-notes.md by hand from this output):
 1. Which /salesorders list params actually filter?
 2. Does the /items list carry item-level stock fields?
 3. Does filter_by=Status.Lowstock work, and on which stock number?
 4. Does the /salesorders list include line items?
 5. Can the Free plan create inventory adjustments?  (only with --write: +1 then -1, net zero)
 6. Response sizes.

Costs about 25 API calls (27 with --write). Prints field names and counts, not record contents.

Usage: uv run python scripts/probe_api.py [--write]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from inventory_agent_bridge.config import load_settings
from inventory_agent_bridge.observability import configure_logging
from inventory_agent_bridge.runtime import open_runtime
from inventory_agent_bridge.zoho.client import ZohoClient
from inventory_agent_bridge.zoho.errors import ZohoError

FIXTURES = Path(__file__).resolve().parent.parent / "tests" / "fixtures"
FAKE_ORG_ID = "900000001"
_SEED_EMAIL = re.compile(r"@example\.com$", re.IGNORECASE)
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_PERSON_KEYS = re.compile(
    r"(_by$|_by_(name|id)$|approver|submitter|salesperson|owner|user_name|^user$)", re.IGNORECASE
)


def sanitize(value: Any, org_id: str, key: str = "") -> Any:
    """Replace the real org id, and scrub anything about the org owner (non-seed people)."""
    if isinstance(value, dict):
        return {k: sanitize(v, org_id, k) for k, v in value.items()}
    if isinstance(value, list):
        return [sanitize(v, org_id, key) for v in value]
    if isinstance(value, str):
        if "email" in key.lower():
            return value if not value or _SEED_EMAIL.search(value) else "owner@example.com"
        if _PERSON_KEYS.search(key) and value:
            return "100000001" if key.endswith("_id") else "Demo User"
        value = _EMAIL.sub(
            lambda m: m.group(0) if _SEED_EMAIL.search(m.group(0)) else "owner@example.com", value
        )
        return value.replace(org_id, FAKE_ORG_ID)
    return value


def save_fixture(name: str, payload: dict[str, Any], org_id: str) -> int:
    FIXTURES.mkdir(parents=True, exist_ok=True)
    text = json.dumps(sanitize(payload, org_id), indent=2, ensure_ascii=False, sort_keys=True)
    (FIXTURES / f"{name}.json").write_text(text + "\n")
    return len(json.dumps(payload))


async def count(client: ZohoClient, path: str, key: str, **params: Any) -> int | str:
    try:
        payload = await client.get(path, {"per_page": 200, **params})
    except ZohoError as exc:
        return f"error: {type(exc).__name__}: {exc}"
    return len(payload.get(key, []))


async def probe(write: bool) -> int:
    settings = load_settings()
    async with open_runtime(settings, profile="seed" if write else "runtime") as rt:
        client = rt.zoho
        org_id = client.organization_id
        if not org_id:
            print("No organization selected; run `uv run iab auth status` first.")
            return 1
        start = rt.governor.snapshot().day_used

        # ---- items --------------------------------------------------------------
        items_page = await client.get("/items", {"per_page": 200})
        items = items_page["items"]
        size = save_fixture("items_list", items_page, org_id)
        print(f"[2] /items list: {len(items)} items, {size} bytes")
        print(f"    item list fields: {sorted(items[0]) if items else []}")
        by_sku = {i.get("sku"): i for i in items}

        low = await client.get("/items", {"filter_by": "Status.Lowstock", "per_page": 200})
        save_fixture("items_lowstock", low, org_id)
        low_skus = sorted(i.get("sku") for i in low["items"])
        print(f"[3] filter_by=Status.Lowstock -> {len(low_skus)}: {low_skus}")
        for basis in ("stock_on_hand", "available_stock", "actual_available_stock"):
            computed = sorted(
                i["sku"]
                for i in items
                if float(i.get("reorder_level") or 0) > 0
                and basis in i
                and float(i[basis] or 0) <= float(i["reorder_level"])
            )
            print(f"    computed on {basis:<23}: {len(computed)} match={computed == low_skus}")

        for params in (
            {"search_text": "kurta"},
            {"sku": "DT-TEE-002"},
            {"name_contains": "Saree"},
            {"sort_column": "stock_on_hand", "sort_order": "A"},
        ):
            print(f"    /items {params}: {await count(client, '/items', 'items', **params)}")

        sku = "DT-GFT-001" if "DT-GFT-001" in by_sku else next(iter(by_sku), None)
        if sku:
            detail = await client.get(f"/items/{by_sku[sku]['item_id']}")
            save_fixture("item_detail_injection", detail, org_id)
            print(f"    item detail fields: {sorted(detail['item'])}")
        cap = by_sku.get("DT-CAP-001")
        if cap:
            detail = await client.get(f"/items/{cap['item_id']}")
            save_fixture("item_detail_hidden_chars", detail, org_id)
            print(f"    hidden-char name kept by Zoho: {detail['item']['name']!r}")

        # ---- sales orders -------------------------------------------------------
        so_page = await client.get("/salesorders", {"per_page": 200})
        orders = so_page["salesorders"]
        size = save_fixture("salesorders_list", so_page, org_id)
        print(f"[4] /salesorders list: {len(orders)} orders, {size} bytes")
        print(f"    list fields: {sorted(orders[0]) if orders else []}")
        print(f"    list has line_items: {bool(orders and 'line_items' in orders[0])}")
        print(f"    statuses: {sorted({o.get('status') for o in orders})}")

        total = len(orders)
        today = datetime.now(ZoneInfo("Asia/Kolkata")).date()
        week_ago = (today - timedelta(days=7)).isoformat()
        sample = next((o for o in orders if o.get("reference_number") == "SEED-005"), None)
        candidates: list[dict[str, Any]] = [
            {"filter_by": "Status.Confirmed"},
            {"filter_by": "Status.Draft"},
            {"status": "confirmed"},
            {"search_text": "SEED-005"},
            {"reference_number": "SEED-005"},
            {"customer_name": sample.get("customer_name") if sample else "Rohan Das"},
            {"salesorder_number": sample.get("salesorder_number") if sample else "SO-00005"},
            {"date_start": week_ago, "date_end": today.isoformat()},
            {"sort_column": "date", "sort_order": "A"},
            {"item_id": by_sku["DT-KUR-001"]["item_id"]} if "DT-KUR-001" in by_sku else {},
        ]
        print(f"[1] /salesorders filters (total {total}; a working filter returns fewer):")
        for params in candidates:
            if params:
                n = await count(client, "/salesorders", "salesorders", **params)
                print(f"    {params}: {n}")

        if sample:
            detail = await client.get(f"/salesorders/{sample['salesorder_id']}")
            save_fixture("salesorder_detail", detail, org_id)
            print(f"    SO detail fields: {sorted(detail['salesorder'])}")
        injected = next((o for o in orders if o.get("reference_number") == "SEED-013"), None)
        if injected:
            detail = await client.get(f"/salesorders/{injected['salesorder_id']}")
            save_fixture("salesorder_detail_injection", detail, org_id)

        # ---- write probe (net zero) --------------------------------------------
        if write and "DT-SOC-001" in by_sku:
            item_id = by_sku["DT-SOC-001"]["item_id"]
            results = []
            for qty in (1, -1):
                try:
                    adj = await client.post(
                        "/inventoryadjustments",
                        {
                            "date": today.isoformat(),
                            "reason": "API probe (net zero)",
                            "adjustment_type": "quantity",
                            "reference_number": f"PROBE-{qty:+d}",
                            "line_items": [{"item_id": item_id, "quantity_adjusted": qty}],
                        },
                    )
                    a = adj.get("inventory_adjustment", {})
                    results.append(f"{qty:+d}: ok status={a.get('status')!r}")
                    if qty == 1:
                        save_fixture("inventoryadjustment_created", adj, org_id)
                except ZohoError as exc:
                    results.append(f"{qty:+d}: {type(exc).__name__}: {exc}")
                    break
            print(f"[5] inventory adjustment on this plan: {results}")

        used = rt.governor.snapshot().day_used - start
        print(f"[6] probe used {used} Zoho API calls; fixtures in {FIXTURES}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true", help="also probe adjustments (+1/-1)")
    args = parser.parse_args()
    configure_logging("WARNING")
    try:
        return asyncio.run(probe(args.write))
    except ZohoError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
