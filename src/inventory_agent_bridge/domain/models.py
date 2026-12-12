"""Agent-facing models, built field by field from raw Zoho payloads (allowlist).

Raw Zoho records carry far more than an agent needs (the sales-order list alone includes the
customer's email and the salesperson's name). Only the fields declared here ever leave the
connector, and every string passes through `clean_text`.

Stock vocabulary (verified live, see docs/zoho-api-notes.md):
- stock_on_hand       physical units in the warehouse
- committed           units promised to confirmed sales orders, not yet shipped
- available_for_sale  stock_on_hand - committed: what can still be sold
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from inventory_agent_bridge.domain.privacy import (
    UNTRUSTED_NOTE,
    clean_text,
    display_name,
    was_truncated,
)

FREE_TEXT_MAX = 500


def _num(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _str(value: Any, max_len: int = 120) -> str:
    return clean_text(value, max_len)


class UntrustedText(BaseModel):
    note: str = Field(default=UNTRUSTED_NOTE)
    fields: dict[str, str]
    truncated: bool = False


def untrusted(**raw: Any) -> UntrustedText | None:
    fields: dict[str, str] = {}
    truncated = False
    for name, value in raw.items():
        text = clean_text(value, FREE_TEXT_MAX)
        if text:
            fields[name] = text
            truncated = truncated or was_truncated(value, text)
    return UntrustedText(fields=fields, truncated=truncated) if fields else None


# ---------------------------------------------------------------------------- items


class ItemSummary(BaseModel):
    item_id: str
    sku: str
    name: str
    unit: str
    status: str
    stock_on_hand: float
    committed: float = Field(description="Units promised to confirmed, unshipped orders.")
    available_for_sale: float = Field(description="stock_on_hand minus committed.")
    reorder_level: float
    below_reorder_level: bool = Field(
        description="True when available_for_sale <= reorder_level and reorder_level > 0."
    )
    rate: float = Field(description="Selling price per unit, in the org currency.")

    @classmethod
    def from_zoho(cls, raw: dict[str, Any]) -> ItemSummary:
        on_hand = _num(raw.get("stock_on_hand"))
        # The list payload calls it available_for_sale, the detail payload
        # available_for_sale_stock; fall back to on-hand when neither is present.
        for_sale = _num(raw.get("available_for_sale", raw.get("available_for_sale_stock", on_hand)))
        reorder = _num(raw.get("reorder_level"))
        return cls(
            item_id=str(raw["item_id"]),
            sku=_str(raw.get("sku"), 60),
            name=_str(raw.get("name")),
            unit=_str(raw.get("unit"), 20),
            status=_str(raw.get("status"), 20),
            stock_on_hand=on_hand,
            committed=max(0.0, on_hand - for_sale),
            available_for_sale=for_sale,
            reorder_level=reorder,
            below_reorder_level=reorder > 0 and for_sale <= reorder,
            rate=_num(raw.get("rate")),
        )


class ItemDetail(ItemSummary):
    purchase_rate: float = Field(description="Cost price per unit.")
    untrusted_text: UntrustedText | None = None

    @classmethod
    def from_zoho(cls, raw: dict[str, Any]) -> ItemDetail:
        summary = ItemSummary.from_zoho(raw)
        return cls(
            **summary.model_dump(),
            purchase_rate=_num(raw.get("purchase_rate")),
            untrusted_text=untrusted(description=raw.get("description")),
        )


class LowStockRow(BaseModel):
    item_id: str
    sku: str
    name: str
    stock_on_hand: float
    committed: float
    available_for_sale: float
    reorder_level: float
    shortfall: float = Field(description="reorder_level - available_for_sale (units).")


# ---------------------------------------------------------------------------- sales orders


class SalesOrderSummary(BaseModel):
    salesorder_id: str
    salesorder_number: str
    reference_number: str
    date: str
    status: str
    customer: str = Field(description="Customer name minimized to 'First L.'.")
    total: float
    currency_code: str
    shipped_status: str
    invoiced_status: str

    @classmethod
    def from_zoho(cls, raw: dict[str, Any]) -> SalesOrderSummary:
        return cls(
            salesorder_id=str(raw["salesorder_id"]),
            salesorder_number=_str(raw.get("salesorder_number"), 40),
            reference_number=_str(raw.get("reference_number"), 60),
            date=_str(raw.get("date"), 10),
            status=_str(raw.get("order_status") or raw.get("status"), 30),
            customer=display_name(raw.get("customer_name")),
            total=_num(raw.get("total")),
            currency_code=_str(raw.get("currency_code"), 5),
            shipped_status=_str(raw.get("shipped_status"), 30),
            invoiced_status=_str(raw.get("invoiced_status"), 30),
        )


class SalesOrderLine(BaseModel):
    item_id: str
    sku: str
    name: str
    quantity: float
    quantity_shipped: float
    quantity_invoiced: float
    rate: float

    @classmethod
    def from_zoho(cls, raw: dict[str, Any]) -> SalesOrderLine:
        return cls(
            item_id=str(raw.get("item_id", "")),
            sku=_str(raw.get("sku"), 60),
            name=_str(raw.get("name")),
            quantity=_num(raw.get("quantity")),
            quantity_shipped=_num(raw.get("quantity_shipped")),
            quantity_invoiced=_num(raw.get("quantity_invoiced")),
            rate=_num(raw.get("rate")),
        )


class SalesOrderDetail(SalesOrderSummary):
    line_items: list[SalesOrderLine]
    untrusted_text: UntrustedText | None = None

    @classmethod
    def from_zoho(cls, raw: dict[str, Any]) -> SalesOrderDetail:
        summary = SalesOrderSummary.from_zoho(raw)
        return cls(
            **summary.model_dump(),
            line_items=[SalesOrderLine.from_zoho(li) for li in raw.get("line_items", [])],
            untrusted_text=untrusted(notes=raw.get("notes")),
        )
