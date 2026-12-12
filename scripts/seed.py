"""Seed the Zoho org with fictional demo data from scripts/seed_data.yaml.

Idempotent: items are keyed by SKU, customers by name, sales orders by reference number, so a
re-run only creates what is missing. Every call goes through the rate governor.

Usage:
    uv run iab auth login --profile seed      # one-time, broader scopes
    uv run python scripts/seed.py --dry-run   # 0 API calls: show the plan
    uv run python scripts/seed.py --max-new 1 # create one record first, to check org settings
    uv run python scripts/seed.py             # everything else
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import yaml

from inventory_agent_bridge.config import load_settings
from inventory_agent_bridge.observability import configure_logging
from inventory_agent_bridge.runtime import open_runtime
from inventory_agent_bridge.zoho.client import ZohoClient
from inventory_agent_bridge.zoho.errors import ZohoError

DATA = Path(__file__).with_name("seed_data.yaml")
MAX_ORDERS = 20  # Zoho Free allows 50 orders/month; keep plenty of headroom


async def list_all(client: ZohoClient, path: str, key: str, max_pages: int = 5) -> list[Any]:
    rows: list[Any] = []
    for page in range(1, max_pages + 1):
        payload = await client.get(path, {"page": page, "per_page": 200})
        rows.extend(payload.get(key, []))
        if not payload.get("page_context", {}).get("has_more_page"):
            break
    return rows


def item_body(item: dict[str, Any]) -> dict[str, Any]:
    body: dict[str, Any] = {
        "name": item["name"],
        "sku": item["sku"],
        "rate": item["rate"],
        "purchase_rate": item["purchase_rate"],
        "unit": "pcs",
        "item_type": "inventory",
        "product_type": "goods",
        "reorder_level": item["reorder_level"],
        "initial_stock": item["stock"],
        "initial_stock_rate": item["purchase_rate"],
    }
    if item.get("description"):
        body["description"] = item["description"]
    return body


def contact_body(customer: dict[str, Any]) -> dict[str, Any]:
    first, _, last = customer["name"].partition(" ")
    return {
        "contact_name": customer["name"],
        "contact_type": "customer",
        "contact_persons": [
            {
                "first_name": first,
                "last_name": last,
                "email": customer["email"],
                "phone": customer["phone"],
                "is_primary_contact": True,
            }
        ],
    }


async def seed(*, dry_run: bool, max_new: int | None) -> int:
    data = yaml.safe_load(DATA.read_text())
    settings = load_settings()
    created = 0

    def budget_left() -> bool:
        return max_new is None or created < max_new

    async with open_runtime(settings, profile="seed") as rt:
        client = rt.zoho
        if not client.organization_id:
            print("No organization selected; run `uv run iab auth status` first.")
            return 1
        before = rt.governor.snapshot().day_used

        if dry_run:
            print(
                f"Plan: {len(data['items'])} items, {len(data['customers'])} customers, "
                f"{len(data['salesorders'])} sales orders (existing records are skipped)."
            )
            return 0

        # ---- items -------------------------------------------------------------------
        existing_items = {i["sku"]: i["item_id"] for i in await list_all(client, "/items", "items")}
        item_ids: dict[str, str] = dict(existing_items)
        for item in data["items"]:
            if item["sku"] in item_ids or not budget_left():
                continue
            payload = await client.post("/items", item_body(item))
            item_ids[item["sku"]] = str(payload["item"]["item_id"])
            created += 1
            print(f"  item      {item['sku']:<11} created")

        # ---- customers ---------------------------------------------------------------
        existing_contacts = {
            c["contact_name"]: c["contact_id"]
            for c in await list_all(client, "/contacts", "contacts")
        }
        customer_ids: dict[str, str] = {}
        for customer in data["customers"]:
            if customer["name"] in existing_contacts:
                customer_ids[customer["key"]] = str(existing_contacts[customer["name"]])
                continue
            if not budget_left():
                continue
            payload = await client.post("/contacts", contact_body(customer))
            customer_ids[customer["key"]] = str(payload["contact"]["contact_id"])
            created += 1
            print(f"  customer  {customer['key']} created")

        # ---- sales orders ------------------------------------------------------------
        existing_orders = {
            so.get("reference_number"): so
            for so in await list_all(client, "/salesorders", "salesorders")
        }
        seeded_already = sum(1 for ref in existing_orders if str(ref).startswith("SEED-"))
        today = datetime.now(ZoneInfo("Asia/Kolkata")).date()  # the org's time zone
        new_orders = 0
        for so in data["salesorders"]:
            if so["ref"] in existing_orders or not budget_left():
                continue
            if seeded_already + new_orders >= MAX_ORDERS:
                print(f"  stopping: {MAX_ORDERS}-order safety cap reached (Zoho Free: 50/month)")
                break
            missing = [sku for sku, _ in so["lines"] if sku not in item_ids]
            if missing or so["customer"] not in customer_ids:
                print(f"  skip      {so['ref']}: missing {missing or so['customer']}")
                continue
            body: dict[str, Any] = {
                "customer_id": customer_ids[so["customer"]],
                "date": (today - timedelta(days=so["days_ago"])).isoformat(),
                "reference_number": so["ref"],
                "line_items": [
                    {"item_id": item_ids[sku], "quantity": qty} for sku, qty in so["lines"]
                ],
            }
            if so.get("notes"):
                body["notes"] = so["notes"]
            payload = await client.post("/salesorders", body)
            so_id = str(payload["salesorder"]["salesorder_id"])
            new_orders += 1
            created += 1
            if so.get("confirm"):
                await client.post(f"/salesorders/{so_id}/status/confirmed", {})
            print(f"  order     {so['ref']} created{' + confirmed' if so.get('confirm') else ''}")

        used = rt.governor.snapshot().day_used - before
        print(f"Done: {created} records created, {used} Zoho API calls used.")
        print(f"Sales orders from the seed now: {seeded_already + new_orders} (cap {MAX_ORDERS}).")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--max-new", type=int, default=None, help="create at most N records")
    args = parser.parse_args()
    configure_logging("WARNING")
    try:
        return asyncio.run(seed(dry_run=args.dry_run, max_new=args.max_new))
    except ZohoError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
