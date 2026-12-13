"""Guarded writes: propose -> human approval (out of band) -> execute.

Zoho applies an inventory adjustment the moment it is created (no draft state; verified live),
so the approval gate must live here, before the API call. Guarantees:

- The agent can only *propose*. Approval happens through `iab changes approve`, which needs an
  interactive terminal and the item's SKU typed by a human. No MCP tool can approve.
- A proposal is single-use and expires (15 min pending; 15 min after approval).
- Execution claims the proposal atomically (`approved -> executing`), so two concurrent execute
  calls cannot both write.
- Precondition: the item must still have the stock / reorder level seen at proposal time;
  otherwise the change is refused and must be re-proposed against fresh numbers.
- The write is never retried automatically. If the outcome is ambiguous (timeout, 5xx), we look
  for an adjustment carrying our reference number before declaring it failed.
- Every step is written to `audit_log` with the actor.
"""

from __future__ import annotations

import json
import secrets
import time
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from inventory_agent_bridge.domain.inventory import InventoryService
from inventory_agent_bridge.domain.privacy import clean_text
from inventory_agent_bridge.store import Store
from inventory_agent_bridge.zoho.client import ZohoClient
from inventory_agent_bridge.zoho.errors import (
    BadArgument,
    InvalidRequest,
    UpstreamError,
    ZohoError,
)

ChangeKind = Literal["stock_adjustment", "reorder_level"]
AdjustReason = Literal["damaged", "stocktake_correction", "lost", "returned_to_stock"]
Status = Literal[
    "pending_approval",
    "approved",
    "rejected",
    "executing",
    "executed",
    "failed",
    "outcome_unknown",
    "expired",
]

TTL_S = 15 * 60

# Models often print ids with typographic dashes (e.g. U+2011 non-breaking hyphen); people then
# copy them into the CLI. Fold every dash-like character to "-" before looking an id up.
_DASHES = dict.fromkeys(
    [0x2010, 0x2011, 0x2012, 0x2013, 0x2014, 0x2015, 0x2212, 0xFE58, 0xFE63, 0xFF0D], "-"
)


def normalize_proposal_id(raw: str) -> str:
    return unicodedata.normalize("NFKC", raw).translate(_DASHES).strip().upper()


REASON_TEXT: dict[str, str] = {
    "damaged": "Damaged goods",
    "stocktake_correction": "Stocktake correction",
    "lost": "Lost / missing stock",
    "returned_to_stock": "Returned to stock",
}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS proposals (
    id            TEXT PRIMARY KEY,
    kind          TEXT NOT NULL,
    item_id       TEXT NOT NULL,
    sku           TEXT NOT NULL,
    name          TEXT NOT NULL,
    payload       TEXT NOT NULL,
    precondition  TEXT NOT NULL,
    status        TEXT NOT NULL,
    created_at    REAL NOT NULL,
    expires_at    REAL NOT NULL,
    approved_by   TEXT,
    approved_at   REAL,
    executed_at   REAL,
    zoho_ref      TEXT,
    result        TEXT
);
CREATE TABLE IF NOT EXISTS audit_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          REAL NOT NULL,
    proposal_id TEXT NOT NULL,
    event       TEXT NOT NULL,
    actor       TEXT NOT NULL,
    detail      TEXT NOT NULL
);
"""


class ChangeError(ZohoError):
    """A change cannot proceed. `agent_code` tells the agent what to do next."""

    def __init__(self, agent_code: str, message: str, hint: str) -> None:
        self.agent_code = agent_code
        self.hint = hint
        super().__init__(message)


class ChangePreview(BaseModel):
    field_name: str = Field(description="What changes: 'stock_on_hand' or 'reorder_level'.")
    before: float
    after: float
    delta: float
    reason: str | None = None
    note: str | None = None


class ProposalView(BaseModel):
    proposal_id: str
    kind: ChangeKind
    status: Status
    item_id: str
    sku: str
    name: str
    preview: ChangePreview
    expires_at: str
    approved_by: str | None = None
    approved_at: str | None = None
    executed_at: str | None = None
    zoho_reference: str | None = Field(None, description="Zoho record id of the executed change.")
    detail: str | None = None


def _iso(ts: float | None) -> str | None:
    return None if ts is None else datetime.fromtimestamp(ts, UTC).isoformat(timespec="seconds")


@dataclass
class _Row:
    id: str
    kind: ChangeKind
    item_id: str
    sku: str
    name: str
    payload: dict[str, Any]
    precondition: dict[str, Any]
    status: Status
    created_at: float
    expires_at: float
    approved_by: str | None
    approved_at: float | None
    executed_at: float | None
    zoho_ref: str | None
    result: dict[str, Any] | None

    def view(self) -> ProposalView:
        p = self.payload
        return ProposalView(
            proposal_id=self.id,
            kind=self.kind,
            status=self.status,
            item_id=self.item_id,
            sku=self.sku,
            name=self.name,
            preview=ChangePreview(
                field_name=p["field"],
                before=p["before"],
                after=p["after"],
                delta=p["after"] - p["before"],
                reason=p.get("reason"),
                note=p.get("note"),
            ),
            expires_at=_iso(self.expires_at) or "",
            approved_by=self.approved_by,
            approved_at=_iso(self.approved_at),
            executed_at=_iso(self.executed_at),
            zoho_reference=self.zoho_ref,
            detail=(self.result or {}).get("detail"),
        )


class ChangeService:
    def __init__(
        self,
        client: ZohoClient,
        inventory: InventoryService,
        store: Store,
        *,
        max_abs_adjust: int = 50,
        daily_write_cap: int = 10,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._client = client
        self._inventory = inventory
        self._db = store.conn
        store.executescript(_SCHEMA)
        self.max_abs_adjust = max_abs_adjust
        self.daily_write_cap = daily_write_cap
        self._clock = clock

    # ------------------------------------------------------------------ propose (agent)
    async def propose_adjustment(
        self, *, item_id: str, delta: int, reason: AdjustReason, note: str | None
    ) -> ProposalView:
        if delta == 0 or abs(delta) > self.max_abs_adjust:
            raise BadArgument(
                f"quantity_delta must be non-zero and at most {self.max_abs_adjust} in size."
            )
        item = await self._fresh_item(item_id)
        before = float(item.get("stock_on_hand") or 0)
        if before + delta < 0:
            raise BadArgument(f"Stock would go negative ({before:g} on hand, delta {delta}).")
        payload = {
            "field": "stock_on_hand",
            "before": before,
            "after": before + delta,
            "delta": delta,
            "reason": reason,
            "note": clean_text(note, 200) or None,
        }
        return self._create("stock_adjustment", item, payload, {"stock_on_hand": before})

    async def propose_reorder_level(self, *, item_id: str, new_level: int) -> ProposalView:
        item = await self._fresh_item(item_id)
        before = float(item.get("reorder_level") or 0)
        if before == new_level:
            raise BadArgument(f"The reorder level is already {new_level}.")
        payload = {"field": "reorder_level", "before": before, "after": float(new_level)}
        return self._create("reorder_level", item, payload, {"reorder_level": before})

    # ------------------------------------------------------------------ human (CLI only)
    def approve(self, proposal_id: str, *, approver: str, typed_sku: str) -> ProposalView:
        proposal_id = normalize_proposal_id(proposal_id)
        row = self._require(proposal_id)
        self._expire_if_needed(row)
        if row.status != "pending_approval":
            raise ChangeError("invalid_argument", f"Proposal is {row.status}.", "")
        if typed_sku.strip() != row.sku:
            raise ChangeError("invalid_argument", "Typed SKU does not match; not approved.", "")
        now = self._clock()
        updated = self._db.execute(
            "UPDATE proposals SET status='approved', approved_by=?, approved_at=?, expires_at=? "
            "WHERE id=? AND status='pending_approval'",
            (approver, now, now + TTL_S, proposal_id),
        ).rowcount
        if updated != 1:
            raise ChangeError("invalid_argument", "Proposal changed while approving.", "")
        self._audit(proposal_id, "approved", approver, {})
        return self._require(proposal_id).view()

    def reject(self, proposal_id: str, *, approver: str) -> ProposalView:
        proposal_id = normalize_proposal_id(proposal_id)
        row = self._require(proposal_id)
        if row.status not in ("pending_approval", "approved"):
            raise ChangeError("invalid_argument", f"Proposal is {row.status}.", "")
        self._db.execute("UPDATE proposals SET status='rejected' WHERE id=?", (proposal_id,))
        self._audit(proposal_id, "rejected", approver, {})
        return self._require(proposal_id).view()

    # ------------------------------------------------------------------ execute (agent)
    async def execute(self, proposal_id: str) -> tuple[ProposalView, bool]:
        """Returns (view, already_executed)."""
        proposal_id = normalize_proposal_id(proposal_id)
        row = self._require(proposal_id)
        self._expire_if_needed(row)
        if row.status == "executed":
            return row.view(), True
        if row.status == "pending_approval":
            raise ChangeError(
                "approval_required",
                "A human has not approved this change yet.",
                f"Ask the user to run `uv run iab changes approve {proposal_id}` in their own "
                "terminal, then call execute_approved_change again. Do not approve it yourself.",
            )
        if row.status != "approved":
            raise ChangeError(
                "invalid_argument" if row.status != "expired" else "proposal_expired",
                f"Proposal is {row.status}; it cannot be executed.",
                "Propose the change again if it is still needed.",
            )
        if self._writes_last_24h() >= self.daily_write_cap:
            raise ChangeError(
                "invalid_argument",
                f"Daily write cap of {self.daily_write_cap} changes reached.",
                "Tell the user; more changes need to wait until tomorrow.",
            )
        claimed = self._db.execute(
            "UPDATE proposals SET status='executing' WHERE id=? AND status='approved'",
            (proposal_id,),
        ).rowcount
        if claimed != 1:
            raise ChangeError("invalid_argument", "Another call is already executing this.", "")
        self._audit(proposal_id, "execute_started", "agent", {})

        try:
            item = await self._fresh_item(row.item_id)
        except ZohoError:
            self._set_status(proposal_id, "approved")  # nothing was written; allow a retry
            raise
        field = row.payload["field"]
        current = float(item.get(field) or 0)
        if current != row.precondition[field]:
            self._finish(proposal_id, "failed", None, f"{field} changed to {current:g}")
            raise ChangeError(
                "precondition_failed",
                f"{row.sku} {field} is now {current:g}, not {row.precondition[field]:g} as when "
                "proposed. Nothing was changed.",
                "Re-check the item and propose a new change if still needed.",
            )

        zoho_ref: str | None
        try:
            zoho_ref = await self._write(row)
        except (UpstreamError, TimeoutError) as exc:
            zoho_ref = await self._reconcile(row)
            if zoho_ref is None:
                self._finish(proposal_id, "outcome_unknown", None, f"ambiguous: {exc}")
                raise ChangeError(
                    "upstream_error",
                    "Zoho did not confirm the change and it could not be found afterwards.",
                    "Do not retry. Tell the user to check the item in Zoho.",
                ) from None
        except InvalidRequest as exc:
            self._finish(proposal_id, "failed", None, exc.detail)
            raise
        self._finish(proposal_id, "executed", zoho_ref, "applied")
        self._inventory.invalidate()
        return self._require(proposal_id).view(), False

    def get(self, proposal_id: str) -> ProposalView:
        row = self._require(proposal_id)
        self._expire_if_needed(row)
        return self._require(proposal_id).view()

    def list_proposals(self, *, include_closed: bool = False) -> list[ProposalView]:
        sql = "SELECT id FROM proposals"
        if not include_closed:
            sql += " WHERE status IN ('pending_approval', 'approved', 'outcome_unknown')"
        ids = [r[0] for r in self._db.execute(sql + " ORDER BY created_at DESC LIMIT 50")]
        return [self.get(i) for i in ids]

    def audit(self, proposal_id: str) -> list[tuple[str, str, str]]:
        rows = self._db.execute(
            "SELECT ts, event, actor FROM audit_log WHERE proposal_id=? ORDER BY id",
            (proposal_id,),
        )
        return [(_iso(ts) or "", event, actor) for ts, event, actor in rows]

    # ------------------------------------------------------------------ internals
    async def _fresh_item(self, item_id: str) -> dict[str, Any]:
        payload = await self._client.get(f"/items/{item_id}")  # bypasses the cache on purpose
        item = payload.get("item")
        if not isinstance(item, dict):
            raise UpstreamError(200, None, "unexpected item payload")
        return item

    async def _write(self, row: _Row) -> str:
        today = datetime.fromtimestamp(self._clock(), UTC).date().isoformat()
        if row.kind == "stock_adjustment":
            p = row.payload
            description = f"Approved by {row.approved_by} via inventory-agent-bridge"
            if p.get("note"):
                description += f": {p['note']}"
            result = await self._client.post(
                "/inventoryadjustments",
                {
                    "date": today,
                    "reason": REASON_TEXT[p["reason"]],
                    "description": description[:500],
                    "adjustment_type": "quantity",
                    "reference_number": row.id,
                    "line_items": [{"item_id": row.item_id, "quantity_adjusted": p["delta"]}],
                },
            )
            return str(result.get("inventory_adjustment", {}).get("inventory_adjustment_id", ""))
        await self._client.put(f"/items/{row.item_id}", {"reorder_level": row.payload["after"]})
        return row.item_id

    async def _reconcile(self, row: _Row) -> str | None:
        """After an ambiguous failure, find out whether the write actually happened."""
        try:
            if row.kind == "stock_adjustment":
                found = await self._client.get(
                    "/inventoryadjustments", {"reference_number": row.id}
                )
                for adj in found.get("inventory_adjustments", []):
                    if adj.get("reference_number") == row.id:
                        return str(adj.get("inventory_adjustment_id", ""))
                return None
            item = await self._fresh_item(row.item_id)
            if float(item.get("reorder_level") or 0) == row.payload["after"]:
                return row.item_id
        except ZohoError:
            return None
        return None

    def _create(
        self,
        kind: ChangeKind,
        item: dict[str, Any],
        payload: dict[str, Any],
        precondition: dict[str, Any],
    ) -> ProposalView:
        proposal_id = f"CHG-{secrets.token_hex(4).upper()}"
        now = self._clock()
        self._db.execute(
            "INSERT INTO proposals(id, kind, item_id, sku, name, payload, precondition, status, "
            "created_at, expires_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                proposal_id,
                kind,
                str(item["item_id"]),
                clean_text(item.get("sku"), 60),
                clean_text(item.get("name"), 120),
                json.dumps(payload),
                json.dumps(precondition),
                "pending_approval",
                now,
                now + TTL_S,
            ),
        )
        self._audit(proposal_id, "proposed", "agent", payload)
        return self._require(proposal_id).view()

    def _require(self, proposal_id: str) -> _Row:
        row = self._db.execute(
            "SELECT id, kind, item_id, sku, name, payload, precondition, status, created_at, "
            "expires_at, approved_by, approved_at, executed_at, zoho_ref, result "
            "FROM proposals WHERE id=?",
            (normalize_proposal_id(proposal_id),),
        ).fetchone()
        if row is None:
            raise ChangeError("not_found", f"No proposal {proposal_id!r}.", "Check the id.")
        return _Row(
            row[0], row[1], row[2], row[3], row[4], json.loads(row[5]), json.loads(row[6]),
            row[7], row[8], row[9], row[10], row[11], row[12], row[13],
            json.loads(row[14]) if row[14] else None,
        )  # fmt: skip

    def _expire_if_needed(self, row: _Row) -> None:
        if row.status in ("pending_approval", "approved") and self._clock() > row.expires_at:
            self._set_status(row.id, "expired")
            self._audit(row.id, "expired", "system", {})
            row.status = "expired"

    def _set_status(self, proposal_id: str, status: Status) -> None:
        self._db.execute("UPDATE proposals SET status=? WHERE id=?", (status, proposal_id))

    def _finish(self, proposal_id: str, status: Status, zoho_ref: str | None, detail: str) -> None:
        self._db.execute(
            "UPDATE proposals SET status=?, executed_at=?, zoho_ref=?, result=? WHERE id=?",
            (status, self._clock(), zoho_ref, json.dumps({"detail": detail}), proposal_id),
        )
        self._audit(proposal_id, status, "agent", {"detail": detail, "zoho_ref": zoho_ref})

    def _writes_last_24h(self) -> int:
        row = self._db.execute(
            "SELECT COUNT(*) FROM proposals WHERE status IN ('executed','executing') "
            "AND executed_at > ?",
            (self._clock() - 86_400,),
        ).fetchone()
        return int(row[0])

    def _audit(self, proposal_id: str, event: str, actor: str, detail: dict[str, Any]) -> None:
        self._db.execute(
            "INSERT INTO audit_log(ts, proposal_id, event, actor, detail) VALUES(?,?,?,?,?)",
            (self._clock(), proposal_id, event, actor, json.dumps(detail)),
        )
