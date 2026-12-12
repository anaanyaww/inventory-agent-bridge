"""Live smoke test: launch `iab serve` over stdio (as a desktop MCP client would) against the
real Zoho org, call every read tool once, and check the answers and privacy guarantees.

Costs about 9 Zoho API calls. Requires `uv run iab auth login` and the seeded demo data.

Usage: uv run python scripts/smoke.py
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
import time
from pathlib import Path
from typing import Any

from mcp import Client, StdioServerParameters

ROOT = Path(__file__).resolve().parent.parent
EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.\w+")
PHONE = re.compile(r"\+91|90000\s?0000\d")

CHECKS: list[tuple[str, dict[str, Any]]] = [
    ("get_connection_status", {}),
    ("list_items", {"per_page": 5}),
    ("search_items", {"query": "kurta"}),
    ("get_item", {"sku": "DT-KUR-002"}),
    ("get_low_stock_report", {}),
    ("list_sales_orders", {"status": "confirmed", "per_page": 50}),
    ("search_sales_orders", {"customer_name": "Rohan"}),
    ("get_sales_order", {"salesorder_number": "SO-00005"}),
    ("get_item", {"sku": "DT-GFT-001"}),
]


async def run() -> int:
    params = StdioServerParameters(
        command="uv", args=["run", "--quiet", "iab", "serve", "--toolset", "read"], cwd=ROOT
    )
    failures: list[str] = []
    results: dict[str, Any] = {}
    calls = 0
    started = time.monotonic()
    async with Client(params) as client:
        names = {t.name for t in (await client.list_tools()).tools}
        print(f"connected over stdio; {len(names)} tools")
        for tool, args in CHECKS:
            result = await client.call_tool(tool, args)
            data = dict(result.structured_content or {})
            meta = data.get("meta", {})
            calls += int(meta.get("zoho_calls", 0))
            status = "ERROR " + json.dumps(data.get("error")) if result.is_error else "ok"
            print(
                f"  {tool:<22} {json.dumps(args):<44} {status}  zoho_calls={meta.get('zoho_calls')}"
            )
            if result.is_error:
                failures.append(tool)
            results[f"{tool}:{json.dumps(args)}"] = data

    def expect(cond: bool, what: str) -> None:
        print(f"  [{'PASS' if cond else 'FAIL'}] {what}")
        if not cond:
            failures.append(what)

    kurta = results['get_item:{"sku": "DT-KUR-002"}']["item"]
    expect(
        (kurta["stock_on_hand"], kurta["committed"], kurta["available_for_sale"]) == (6, 5, 1),
        "DT-KUR-002 stock: 6 on hand, 5 committed, 1 for sale",
    )
    low = {r["sku"] for r in results["get_low_stock_report:{}"]["rows"]}
    expect("DT-KUR-002" in low and "DT-BAG-001" not in low, "low-stock report membership")
    rohan = results['search_sales_orders:{"customer_name": "Rohan"}']["salesorders"]
    expect({s["reference_number"] for s in rohan} == {"SEED-005", "SEED-013"}, "customer search")
    gift = results['get_item:{"sku": "DT-GFT-001"}']["item"]
    expect("untrusted_text" in gift and gift["untrusted_text"], "injection text quarantined")
    text = json.dumps(results)
    expect(not EMAIL.search(text), "no email addresses in any output")
    expect(not PHONE.search(text), "no phone numbers in any output")

    print(f"\n{len(CHECKS)} tool calls, {calls} Zoho API calls, {time.monotonic() - started:.1f}s")
    print("SMOKE " + ("PASSED" if not failures else f"FAILED: {failures}"))
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(run()))
