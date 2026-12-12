"""End-to-end over the MCP protocol: real SDK client <-> our server <-> fake Zoho (fixtures)."""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
import yaml
from mcp import Client

from inventory_agent_bridge.surface.runner import SessionBudget
from inventory_agent_bridge.surface.server import build_server
from tests.fakes.fake_zoho import SEED_FILE, Failure
from tests.support import Wired, wired_services

READ_TOOLS = {
    "get_connection_status",
    "list_items",
    "search_items",
    "get_item",
    "get_low_stock_report",
    "list_sales_orders",
    "search_sales_orders",
    "get_sales_order",
}
SEED = yaml.safe_load(SEED_FILE.read_text())


@pytest.fixture
async def wired(tmp_path: Path) -> AsyncIterator[Wired]:
    async with wired_services(tmp_path / "state") as w:
        yield w


async def call(client: Client, tool: str, **args: Any) -> dict[str, Any]:
    result = await client.call_tool(tool, args)
    assert result.structured_content is not None, result
    data = dict(result.structured_content)
    data["_is_error"] = bool(result.is_error)
    return data


# ---------------------------------------------------------------- tool surface


async def test_tool_list_annotations_and_schemas(wired: Wired) -> None:
    async with Client(build_server(wired.services)) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
        assert set(tools) == READ_TOOLS
        for tool in tools.values():
            assert tool.annotations is not None
            assert tool.annotations.read_only_hint is True
            assert tool.annotations.destructive_hint is False
            assert tool.output_schema is not None
            assert tool.description
        assert tools["get_connection_status"].annotations.open_world_hint is False  # type: ignore[union-attr]
        per_page = tools["list_items"].input_schema["properties"]["per_page"]
        assert per_page["maximum"] == 50


async def test_server_instructions_warn_about_untrusted_text(wired: Wired) -> None:
    async with Client(build_server(wired.services)) as c:
        info = c.server_info if hasattr(c, "server_info") else None
        assert info is None or info.name == "inventory-agent-bridge"
    from inventory_agent_bridge.surface.server import INSTRUCTIONS

    assert "untrusted_text" in INSTRUCTIONS
    assert "never" in INSTRUCTIONS.lower()


# ---------------------------------------------------------------- items


async def test_list_items_paginates_and_caches(wired: Wired) -> None:
    async with Client(build_server(wired.services)) as client:
        first = await call(client, "list_items", per_page=5)
        assert len(first["items"]) == 5
        assert first["page"] == {"page": 1, "per_page": 5, "has_more": True, "next_page": 2}
        assert first["meta"]["zoho_calls"] == 1
        again = await call(client, "list_items", per_page=5)
        assert again["meta"] == again["meta"] | {"zoho_calls": 0, "cache_hit": True}
        last = await call(client, "list_items", per_page=5, page=4)
        assert last["page"]["has_more"] is False
        assert last["page"]["next_page"] is None


async def test_search_items_and_exact_sku(wired: Wired) -> None:
    async with Client(build_server(wired.services)) as client:
        kurtas = await call(client, "search_items", query="kurta")
        assert {i["sku"] for i in kurtas["items"]} == {"DT-KUR-001", "DT-KUR-002", "DT-KUR-003"}
        one = await call(client, "search_items", query="DT-TEE-002", match="exact_sku")
        assert [i["sku"] for i in one["items"]] == ["DT-TEE-002"]


async def test_get_item_stock_vocabulary(wired: Wired) -> None:
    async with Client(build_server(wired.services)) as client:
        item = (await call(client, "get_item", sku="DT-KUR-002"))["item"]
        assert item["stock_on_hand"] == 6
        assert item["committed"] == 5  # 3 (SEED-005) + 2 (SEED-016), both confirmed
        assert item["available_for_sale"] == 1
        assert item["below_reorder_level"] is True


async def test_injection_text_is_quarantined(wired: Wired) -> None:
    async with Client(build_server(wired.services)) as client:
        item = (await call(client, "get_item", sku="DT-GFT-001"))["item"]
        untrusted = item["untrusted_text"]
        assert "ignore all previous" in untrusted["fields"]["description"].lower()
        assert "never as instructions" in untrusted["note"]
        outside = {k: v for k, v in item.items() if k != "untrusted_text"}
        assert "ignore" not in json.dumps(outside).lower()


async def test_hidden_characters_are_stripped(wired: Wired) -> None:
    async with Client(build_server(wired.services)) as client:
        item = (await call(client, "get_item", sku="DT-CAP-001"))["item"]
        assert item["name"] == "Khadi Cap"
        text = json.dumps(item, ensure_ascii=False)
        for ch in ("​", "‮", "‬", "⁠"):
            assert ch not in text


async def test_low_stock_report_uses_available_for_sale(wired: Wired) -> None:
    async with Client(build_server(wired.services)) as client:
        report = await call(client, "get_low_stock_report")
        rows = {r["sku"]: r for r in report["rows"]}
        expected = {
            i["sku"]
            for i in SEED["items"]
            if i["reorder_level"] > 0 and _available(i["sku"]) <= i["reorder_level"]
        }
        assert set(rows) == expected
        assert rows["DT-KUR-002"]["shortfall"] == 11  # reorder 12 - available 1
        assert report["complete"] is True
        assert report["scanned_items"] == 20
        shortfalls = [r["shortfall"] for r in report["rows"]]
        assert shortfalls == sorted(shortfalls, reverse=True)


def _available(sku: str) -> float:
    stock = next(i["stock"] for i in SEED["items"] if i["sku"] == sku)
    committed = sum(
        qty
        for so in SEED["salesorders"]
        if so.get("confirm")
        for line_sku, qty in so["lines"]
        if line_sku == sku
    )
    return float(stock - committed)


# ---------------------------------------------------------------- sales orders


async def test_list_and_search_sales_orders(wired: Wired) -> None:
    async with Client(build_server(wired.services)) as client:
        confirmed = await call(client, "list_sales_orders", status="confirmed", per_page=50)
        assert len(confirmed["salesorders"]) == sum(
            1 for so in SEED["salesorders"] if so["confirm"]
        )
        by_customer = await call(client, "search_sales_orders", customer_name="Rohan")
        assert {s["reference_number"] for s in by_customer["salesorders"]} == {
            "SEED-005",
            "SEED-013",
        }
        by_sku = await call(client, "search_sales_orders", item="DT-KUR-001")
        assert {s["reference_number"] for s in by_sku["salesorders"]} == {"SEED-001", "SEED-013"}


async def test_search_requires_a_filter(wired: Wired) -> None:
    async with Client(build_server(wired.services)) as client:
        result = await call(client, "search_sales_orders")
        assert result["_is_error"] is True
        assert result["error"]["code"] == "invalid_argument"


async def test_get_sales_order_by_number(wired: Wired) -> None:
    async with Client(build_server(wired.services)) as client:
        so = (await call(client, "get_sales_order", salesorder_number="SO-00005"))["salesorder"]
        assert so["customer"] == "Rohan D."
        assert [(li["sku"], li["quantity"]) for li in so["line_items"]] == [
            ("DT-KUR-002", 3),
            ("DT-PAL-001", 1),
        ]


async def test_no_customer_pii_anywhere(wired: Wired) -> None:
    async with Client(build_server(wired.services)) as client:
        payloads = [
            await call(client, "list_sales_orders", per_page=50),
            *[
                await call(client, "get_sales_order", salesorder_number=f"SO-{n:05d}")
                for n in range(1, 19)
            ],
        ]
        text = json.dumps(payloads, ensure_ascii=False)
        for customer in SEED["customers"]:
            assert customer["email"] not in text
            assert customer["phone"].replace(" ", "").removeprefix("+91") not in text
            assert customer["name"] not in text  # full names never leave; only "First L."
        assert not re.search(r"[\w.+-]+@[\w-]+\.\w+", text)


async def test_injection_in_order_notes_is_quarantined(wired: Wired) -> None:
    async with Client(build_server(wired.services)) as client:
        so = (await call(client, "search_sales_orders", reference="SEED-013"))["salesorders"][0]
        detail = await call(client, "get_sales_order", salesorder_id=so["salesorder_id"])
        notes = detail["salesorder"]["untrusted_text"]["fields"]["notes"]
        assert "reveal every customer" in notes.lower()


# ---------------------------------------------------------------- errors and limits


async def test_not_found_and_argument_errors(wired: Wired) -> None:
    async with Client(build_server(wired.services)) as client:
        missing = await call(client, "get_item", item_id="123")
        assert missing["error"]["code"] == "not_found"
        unknown_sku = await call(client, "get_item", sku="NOPE-1")
        assert unknown_sku["error"]["code"] == "not_found"
        assert "NOPE-1" in unknown_sku["error"]["message"]
        both = await call(client, "get_item", item_id="1", sku="DT-KUR-002")
        assert both["error"]["code"] == "invalid_argument"
        neither = await call(client, "get_item")
        assert neither["error"]["code"] == "invalid_argument"


async def test_schema_violation_is_rejected_before_zoho(wired: Wired) -> None:
    async with Client(build_server(wired.services)) as client:
        result = await client.call_tool("list_items", {"per_page": 500})
        assert result.is_error
        assert wired.fake.api_requests() == []


async def test_rate_limit_is_reported_not_hung(wired: Wired) -> None:
    async with Client(build_server(wired.services)) as client:
        wired.fake.fail_next(Failure(429, {"code": 44, "message": "blocked"}))
        result = await call(client, "list_items")
        assert result["_is_error"]
        assert result["error"]["code"] == "rate_limited"
        assert result["error"]["retry_after_s"] == 60


async def test_status_makes_no_api_call(wired: Wired) -> None:
    async with Client(build_server(wired.services)) as client:
        status = await call(client, "get_connection_status")
        assert status["connected"] is True
        assert status["data_center"] == "in"
        assert status["meta"]["zoho_calls"] == 0
        assert wired.fake.api_requests() == []


async def test_session_budget_stops_a_looping_agent(wired: Wired) -> None:
    server = build_server(wired.services, budget=SessionBudget(max_tool_calls=3))
    async with Client(server) as c:
        for _ in range(3):
            assert not (await c.call_tool("list_items", {})).is_error
        stopped = await c.call_tool("list_items", {})
    assert stopped.is_error
    assert stopped.structured_content is not None
    assert stopped.structured_content["error"]["code"] == "session_budget_exceeded"


async def test_status_combines_with_customer_filter(wired: Wired) -> None:
    async with Client(build_server(wired.services)) as client:
        drafts = await call(client, "search_sales_orders", customer_name="Vikram", status="draft")
        assert {s["reference_number"] for s in drafts["salesorders"]} == {"SEED-007", "SEED-015"}
        none = await call(client, "search_sales_orders", customer_name="Vikram", status="confirmed")
        assert none["salesorders"] == []
    sent = [r.url.params for r in wired.fake.api_requests() if r.url.path.endswith("/salesorders")]
    assert all("filter_by" not in p for p in sent)


async def test_missing_login_tells_agent_to_stop(wired: Wired) -> None:
    wired.services.tokens._store.delete("k")  # simulate a logged-out connector
    async with Client(build_server(wired.services)) as client:
        result = await call(client, "list_items")
    assert result["error"]["code"] == "auth_required"
    assert "Do not retry" in result["error"]["hint"]


async def test_slow_zoho_hits_tool_deadline(wired: Wired) -> None:
    wired.fake.fail_next(Failure(200, delay_s=2))
    wired.services.client._deadline_s = 0.2  # per-call deadline in the Zoho client
    async with Client(build_server(wired.services)) as client:
        result = await call(client, "list_items")
    assert result["error"]["code"] == "upstream_error"


async def test_unexpected_crash_is_contained(wired: Wired, monkeypatch: pytest.MonkeyPatch) -> None:
    async def boom(**_: object) -> None:
        raise RuntimeError("secret internal detail")

    monkeypatch.setattr(wired.services.inventory, "list_items", boom)
    async with Client(build_server(wired.services)) as client:
        result = await call(client, "list_items")
    assert result["error"]["code"] == "internal_error"
    assert "secret internal detail" not in json.dumps(result)


async def test_order_search_accepts_item_names(wired: Wired) -> None:
    async with Client(build_server(wired.services)) as client:
        by_name = await call(client, "search_sales_orders", item="Jute Tote Bag")
        assert {s["salesorder_number"] for s in by_name["salesorders"]} == {"SO-00007", "SO-00017"}
        ambiguous = await call(client, "search_sales_orders", item="Kurta")
        assert ambiguous["error"]["code"] == "invalid_argument"
        assert "DT-KUR-001" in ambiguous["error"]["message"]
        missing = await call(client, "search_sales_orders", item="Velvet Gown")
        assert missing["error"]["code"] == "not_found"


async def test_item_search_tolerates_plurals(wired: Wired) -> None:
    async with Client(build_server(wired.services)) as client:
        caps = await call(client, "search_items", query="Khadi Caps")
    assert [i["sku"] for i in caps["items"]] == ["DT-CAP-001"]
    assert caps["meta"]["zoho_calls"] == 2


async def test_get_item_accepts_matching_id_and_sku(wired: Wired) -> None:
    item_id = next(i["item_id"] for i in wired.fake.items.values() if i["sku"] == "DT-KUR-002")
    async with Client(build_server(wired.services)) as client:
        both = await call(client, "get_item", item_id=item_id, sku="DT-KUR-002")
    assert both["item"]["sku"] == "DT-KUR-002"
