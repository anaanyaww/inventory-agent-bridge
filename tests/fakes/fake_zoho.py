"""In-memory fake of the Zoho accounts server and Inventory API, for tests and offline evals.

Plugged in with `httpx.MockTransport(fake.handler)`. It mirrors the live behavior recorded in
docs/zoho-api-notes.md: `{"code": 0, ...}` envelopes, `page_context` pagination, 401 for unknown
tokens, the sales-order filters that work server-side, committed stock, and immediate
inventory adjustments. Failures can be injected (429 with codes 44/45/1070, 5xx, network
errors, slow responses).

`FakeZoho.from_fixtures()` loads the sanitized live recordings in tests/fixtures plus the seed
file, giving a realistic 20-item / 18-order dataset with zero API quota.
"""

from __future__ import annotations

import asyncio
import copy
import itertools
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import yaml

ORG_ID = "900000001"  # fictional; real org ids never appear in tests or fixtures
API_PREFIX = "/inventory/v1"
ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "tests" / "fixtures"
SEED_FILE = ROOT / "scripts" / "seed_data.yaml"
_STOCK_KEYS = ("stock_on_hand", "available_stock", "actual_available_stock", "available_for_sale")


@dataclass
class Failure:
    status: int = 500
    payload: dict[str, Any] | None = None
    headers: dict[str, str] | None = None
    exception: type[Exception] | None = None
    delay_s: float = 0.0


def _load(name: str) -> dict[str, Any]:
    data = json.loads((FIXTURES / f"{name}.json").read_text())
    assert isinstance(data, dict)
    return data


@dataclass
class FakeZoho:
    items: dict[str, dict[str, Any]] = field(default_factory=dict)
    salesorders: dict[str, dict[str, Any]] = field(default_factory=dict)
    adjustments: list[dict[str, Any]] = field(default_factory=list)
    valid_tokens: set[str] = field(default_factory=lambda: {"access-1"})
    failures: list[Failure] = field(default_factory=list)
    requests: list[httpx.Request] = field(default_factory=list)
    token_mints: int = 0
    _ids: itertools.count[int] = field(default_factory=lambda: itertools.count(5000))

    # ------------------------------------------------------------------ dataset
    @classmethod
    def from_fixtures(cls) -> FakeZoho:
        fake = cls()
        descriptions = {
            d["item"]["item_id"]: d["item"].get("description", "")
            for d in (_load("item_detail_injection"), _load("item_detail_hidden_chars"))
        }
        for row in _load("items_list")["items"]:
            item = copy.deepcopy(row)
            if row["item_id"] in descriptions:
                item["description"] = descriptions[row["item_id"]]
            fake.items[str(item["item_id"])] = item

        recorded = {
            d["salesorder"]["salesorder_id"]: d["salesorder"]
            for d in (_load("salesorder_detail"), _load("salesorder_detail_injection"))
        }
        seed = {so["ref"]: so for so in yaml.safe_load(SEED_FILE.read_text())["salesorders"]}
        by_sku = {i["sku"]: i for i in fake.items.values()}
        for row in _load("salesorders_list")["salesorders"]:
            so = copy.deepcopy(row)
            if row["salesorder_id"] in recorded:
                so.update(copy.deepcopy(recorded[row["salesorder_id"]]))
            else:
                spec = seed[row["reference_number"]]
                so["notes"] = spec.get("notes", "")
                so["line_items"] = [
                    {
                        "item_id": by_sku[sku]["item_id"],
                        "sku": sku,
                        "name": by_sku[sku]["name"],
                        "quantity": float(qty),
                        "quantity_shipped": 0.0,
                        "quantity_invoiced": 0.0,
                        "rate": float(by_sku[sku]["rate"]),
                    }
                    for sku, qty in spec["lines"]
                ]
            fake.salesorders[str(so["salesorder_id"])] = so
        return fake

    # ------------------------------------------------------------------ test controls
    def fail_next(self, failure: Failure, times: int = 1) -> None:
        self.failures.extend(copy.copy(failure) for _ in range(times))

    def expire_tokens(self) -> None:
        self.valid_tokens.clear()

    def api_requests(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.path.startswith(API_PREFIX)]

    def add_item(self, **fields: Any) -> dict[str, Any]:
        item_id = str(fields.pop("item_id", next(self._ids)))
        item = {
            "item_id": item_id,
            "name": f"Item {item_id}",
            "sku": f"SKU-{item_id}",
            "status": "active",
            "unit": "pcs",
            "rate": 100.0,
            "purchase_rate": 60.0,
            "reorder_level": 0.0,
            "stock_on_hand": 0.0,
            "available_stock": 0.0,
            "actual_available_stock": 0.0,
            "available_for_sale": 0.0,
            "description": "",
        } | fields
        self.items[item_id] = item
        return item

    # ------------------------------------------------------------------ transport
    async def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.host.startswith("accounts."):
            return self._accounts(request)
        if self.failures:
            failure = self.failures.pop(0)
            if failure.delay_s:
                await asyncio.sleep(failure.delay_s)
            if failure.exception is not None:
                raise failure.exception("injected", request=request)  # type: ignore[call-arg]
            return httpx.Response(
                failure.status,
                json=failure.payload or {"code": -1, "message": "injected failure"},
                headers=failure.headers,
            )

        auth = request.headers.get("Authorization", "")
        if auth.removeprefix("Zoho-oauthtoken ") not in self.valid_tokens:
            return _resp(401, code=57, message="You are not authorized to perform this operation")

        path = request.url.path.removeprefix(API_PREFIX)
        params = dict(request.url.params)
        if path != "/organizations" and params.get("organization_id") != ORG_ID:
            return _resp(400, code=6041, message="Organization ID is invalid")
        return self._route(request.method, path, params, request)

    def _accounts(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/oauth/v2/token":
            self.token_mints += 1
            token = f"access-{self.token_mints + 1}"
            self.valid_tokens.add(token)
            return httpx.Response(
                200,
                json={
                    "access_token": token,
                    "api_domain": "https://www.zohoapis.in",
                    "token_type": "Bearer",
                    "expires_in": 3600,
                },
            )
        return httpx.Response(404)

    def _route(
        self, method: str, path: str, params: dict[str, str], request: httpx.Request
    ) -> httpx.Response:
        if method == "GET" and path == "/organizations":
            return _resp(
                organizations=[
                    {
                        "organization_id": ORG_ID,
                        "name": "Demo Threads (fake)",
                        "is_default_org": True,
                        "currency_code": "INR",
                        "time_zone": "Asia/Calcutta",
                    }
                ]
            )
        if method == "GET" and path == "/items":
            rows = [i for i in self.items.values() if _item_matches(i, params)]
            return _paged("items", _sorted(rows, params), params)
        if m := re.fullmatch(r"/items/(\d+)", path):
            item = self.items.get(m.group(1))
            if item is None:
                return _resp(404, code=1002, message="Item does not exist.")
            if method == "PUT":
                item.update(_json_body(request))
            detail = dict(item)
            for_sale = float(detail.get("available_for_sale") or 0)
            detail["available_for_sale_stock"] = for_sale
            detail["committed_stock"] = float(detail["stock_on_hand"]) - for_sale
            return _resp(item=detail)
        if method == "GET" and path == "/salesorders":
            rows = [s for s in self.salesorders.values() if _order_matches(s, params)]
            listed = [
                {k: v for k, v in s.items() if k not in ("line_items", "notes")} for s in rows
            ]
            return _paged("salesorders", listed, params)
        if m := re.fullmatch(r"/salesorders/(\d+)", path):
            so = self.salesorders.get(m.group(1))
            if so is None:
                return _resp(404, code=36004, message="Sales order does not exist.")
            return _resp(salesorder=so)
        if method == "POST" and path == "/inventoryadjustments":
            body = _json_body(request)
            adj = {"inventory_adjustment_id": str(next(self._ids)), "status": "adjusted", **body}
            for line in body.get("line_items", []):
                item = self.items[str(line["item_id"])]
                for key in _STOCK_KEYS:
                    item[key] = float(item.get(key) or 0) + float(line["quantity_adjusted"])
            self.adjustments.append(adj)
            return _resp(201, inventory_adjustment=adj)
        if method == "GET" and path == "/inventoryadjustments":
            ref = params.get("reference_number")
            rows = [a for a in self.adjustments if ref is None or a.get("reference_number") == ref]
            return _paged("inventory_adjustments", rows, params)
        return _resp(404, code=5, message="Invalid URL Passed")


def _resp(
    status: int = 200, *, code: int = 0, message: str = "success", **body: Any
) -> httpx.Response:
    return httpx.Response(status, json={"code": code, "message": message, **body})


def _json_body(request: httpx.Request) -> dict[str, Any]:
    data = json.loads(request.content or b"{}")
    assert isinstance(data, dict)
    return data


def _item_matches(item: dict[str, Any], params: dict[str, str]) -> bool:
    if (text := params.get("search_text")) and not any(
        text.lower() in str(item.get(k, "")).lower() for k in ("name", "sku")
    ):
        return False
    if (sku := params.get("sku")) and item.get("sku") != sku:
        return False
    if (part := params.get("name_contains")) and part.lower() not in str(item["name"]).lower():
        return False
    status = params.get("filter_by", "Status.All")
    if status == "Status.Active" and item.get("status") != "active":
        return False
    if status == "Status.Inactive" and item.get("status") != "inactive":
        return False
    if status == "Status.Lowstock":  # Zoho compares on-hand stock, ignoring committed units
        reorder = float(item.get("reorder_level") or 0)
        return reorder > 0 and float(item["stock_on_hand"]) <= reorder
    return True


def _sorted(rows: list[dict[str, Any]], params: dict[str, str]) -> list[dict[str, Any]]:
    column = params.get("sort_column")
    if not column:
        return rows
    return sorted(rows, key=lambda r: r.get(column) or 0, reverse=params.get("sort_order") == "D")


def _order_matches(so: dict[str, Any], params: dict[str, str]) -> bool:
    if "filter_by" in params:  # live Zoho: filter_by overrides every other filter
        status = params["filter_by"].removeprefix("Status.").lower()
        return status == "all" or so.get("status") == status
    if (s := params.get("status")) and so.get("status") != s:
        return False
    for key in ("salesorder_number", "reference_number"):
        if (v := params.get(key)) and so.get(key) != v:
            return False
    if (exact := params.get("customer_name")) and so.get("customer_name") != exact:
        return False  # live Zoho: customer_name is an exact match
    name = params.get("customer_name_contains")
    if name and name.lower() not in str(so.get("customer_name")).lower():
        return False
    if (text := params.get("search_text")) and not any(
        text.lower() in str(so.get(k, "")).lower()
        for k in ("salesorder_number", "reference_number", "customer_name")
    ):
        return False
    if (start := params.get("date_start")) and so["date"] < start:
        return False
    if (end := params.get("date_end")) and so["date"] > end:
        return False
    item_id = params.get("item_id")
    return not item_id or any(li.get("item_id") == item_id for li in so.get("line_items", []))


def _paged(key: str, rows: list[dict[str, Any]], params: dict[str, str]) -> httpx.Response:
    page = int(params.get("page", 1))
    per_page = int(params.get("per_page", 200))
    start = (page - 1) * per_page
    body: dict[str, Any] = {
        "code": 0,
        "message": "success",
        key: rows[start : start + per_page],
        "page_context": {
            "page": page,
            "per_page": per_page,
            "has_more_page": start + per_page < len(rows),
        },
    }
    return httpx.Response(200, json=body)
