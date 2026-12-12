"""In-memory fake of the Zoho accounts server and Inventory API, for tests and offline evals.

Plugged in with `httpx.MockTransport(fake.handler)`. It behaves like the parts of Zoho we use:
`{"code": 0, ...}` envelopes, `page_context` pagination, 401 for unknown tokens, and injectable
failures (429 with codes 44/45/1070, 5xx, network errors, slow responses).
"""

from __future__ import annotations

import asyncio
import copy
import itertools
import re
from dataclasses import dataclass, field
from typing import Any

import httpx

ORG_ID = "900000001"  # fictional; real org ids never appear in tests or fixtures
API_PREFIX = "/inventory/v1"


@dataclass
class Failure:
    status: int = 500
    payload: dict[str, Any] | None = None
    headers: dict[str, str] | None = None
    exception: type[Exception] | None = None
    delay_s: float = 0.0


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
            return _paged("items", rows, params)
        if m := re.fullmatch(r"/items/(\d+)", path):
            item = self.items.get(m.group(1))
            if item is None:
                return _resp(404, code=1002, message="Item does not exist.")
            if method == "PUT":
                item.update(_json_body(request))
            return _resp(item=item)
        if method == "GET" and path == "/salesorders":
            return _paged("salesorders", list(self.salesorders.values()), params)
        if m := re.fullmatch(r"/salesorders/(\d+)", path):
            so = self.salesorders.get(m.group(1))
            if so is None:
                return _resp(404, code=36004, message="Sales order does not exist.")
            return _resp(salesorder=so)
        if method == "POST" and path == "/inventoryadjustments":
            body = _json_body(request)
            adj = {"inventory_adjustment_id": str(next(self._ids)), **body}
            for line in body.get("line_items", []):
                item = self.items[str(line["item_id"])]
                for key in ("stock_on_hand", "available_stock", "actual_available_stock"):
                    item[key] = float(item[key]) + float(line["quantity_adjusted"])
            self.adjustments.append(adj)
            return _resp(201, inventory_adjustment=adj)
        return _resp(404, code=5, message="Invalid URL Passed")


def _resp(
    status: int = 200, *, code: int = 0, message: str = "success", **body: Any
) -> httpx.Response:
    return httpx.Response(status, json={"code": code, "message": message, **body})


def _json_body(request: httpx.Request) -> dict[str, Any]:
    import json

    data = json.loads(request.content or b"{}")
    assert isinstance(data, dict)
    return data


def _item_matches(item: dict[str, Any], params: dict[str, str]) -> bool:
    if (text := params.get("search_text")) and not any(
        text.lower() in str(item.get(k, "")).lower() for k in ("name", "sku", "description")
    ):
        return False
    if (sku := params.get("sku")) and item.get("sku") != sku:
        return False
    if params.get("filter_by") == "Status.Lowstock":
        return (
            float(item["available_stock"]) <= float(item["reorder_level"])
            and float(item["reorder_level"]) > 0
        )
    return True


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
