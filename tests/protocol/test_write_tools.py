"""Guarded writes over MCP: propose -> human approval (out of band) -> execute."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from mcp import Client

from inventory_agent_bridge.cli import main
from inventory_agent_bridge.domain.changes import ChangeService
from inventory_agent_bridge.surface.server import READ_ONLY, build_server
from tests.fakes.fake_zoho import Failure
from tests.support import Wired, wired_services

WRITE_TOOLS = {
    "propose_stock_adjustment",
    "propose_reorder_level_change",
    "execute_approved_change",
    "get_change_status",
}


class Clock:
    def __init__(self) -> None:
        self.t = 1_800_000_000.0

    def __call__(self) -> float:
        return self.t


@pytest.fixture
async def wired(tmp_path: Path) -> AsyncIterator[Wired]:
    async with wired_services(tmp_path / "state", with_store=True) as w:
        yield w


def changes(w: Wired) -> ChangeService:
    assert w.services.changes is not None
    return w.services.changes


async def call(client: Client, tool: str, **args: Any) -> dict[str, Any]:
    result = await client.call_tool(tool, args)
    assert result.structured_content is not None, result
    return {**result.structured_content, "_is_error": bool(result.is_error)}


def adjustment_posts(w: Wired) -> list[httpx.Request]:
    return [
        r
        for r in w.fake.api_requests()
        if r.method == "POST" and r.url.path.endswith("/inventoryadjustments")
    ]


def sku_item(w: Wired, sku: str) -> dict[str, Any]:
    return next(i for i in w.fake.items.values() if i["sku"] == sku)


# ---------------------------------------------------------------- tool surface


async def test_read_toolset_has_no_write_tools(wired: Wired) -> None:
    async with Client(build_server(wired.services, toolset="read")) as c:
        names = {t.name for t in (await c.list_tools()).tools}
    assert not names & WRITE_TOOLS


async def test_write_tool_annotations(wired: Wired) -> None:
    async with Client(build_server(wired.services, toolset="all")) as c:
        tools = {t.name: t for t in (await c.list_tools()).tools}
    assert set(tools) >= WRITE_TOOLS
    execute = tools["execute_approved_change"].annotations
    assert execute is not None
    assert (execute.read_only_hint, execute.destructive_hint, execute.idempotent_hint) == (
        False,
        True,
        True,
    )
    propose = tools["propose_stock_adjustment"].annotations
    assert propose is not None
    assert propose.read_only_hint is False
    assert propose.destructive_hint is False
    assert tools["get_change_status"].annotations.read_only_hint is True  # type: ignore[union-attr]
    assert tools["list_items"].annotations == READ_ONLY


# ---------------------------------------------------------------- the happy path


async def test_propose_approve_execute(wired: Wired) -> None:
    before = sku_item(wired, "DT-SOC-001")["stock_on_hand"]
    async with Client(build_server(wired.services, toolset="all")) as c:
        proposed = await call(
            c, "propose_stock_adjustment", sku="DT-SOC-001", quantity_delta=-3, reason="damaged"
        )
        pid = proposed["proposal"]["proposal_id"]
        assert proposed["proposal"]["status"] == "pending_approval"
        assert proposed["proposal"]["preview"]["before"] == before
        assert proposed["proposal"]["preview"]["after"] == before - 3
        assert f"iab changes approve {pid}" in proposed["next_step"]

        early = await call(c, "execute_approved_change", proposal_id=pid)
        assert early["_is_error"]
        assert early["error"]["code"] == "approval_required"
        assert "Do not approve it yourself" in early["error"]["hint"]
        assert adjustment_posts(wired) == []  # nothing written before approval

        changes(wired).approve(pid, approver="human", typed_sku="DT-SOC-001")
        done = await call(c, "execute_approved_change", proposal_id=pid)
        assert done["proposal"]["status"] == "executed"
        assert done["already_executed"] is False

        again = await call(c, "execute_approved_change", proposal_id=pid)
        assert again["already_executed"] is True

        status = await call(c, "get_change_status", proposal_id=pid)
        assert status["proposal"]["status"] == "executed"

    posts = adjustment_posts(wired)
    assert len(posts) == 1  # double execute did not double-write
    body = json.loads(posts[0].content)
    assert body["reference_number"] == pid
    assert body["line_items"][0]["quantity_adjusted"] == -3
    assert body["reason"] == "Damaged goods"
    assert "Approved by human" in body["description"]
    assert sku_item(wired, "DT-SOC-001")["stock_on_hand"] == before - 3
    events = [e for _, e, _ in changes(wired).audit(pid)]
    assert events == ["proposed", "approved", "execute_started", "executed"]


async def test_reorder_level_change(wired: Wired) -> None:
    svc = changes(wired)
    item = sku_item(wired, "DT-MSK-001")
    view = await svc.propose_reorder_level(item_id=item["item_id"], new_level=10)
    svc.approve(view.proposal_id, approver="human", typed_sku="DT-MSK-001")
    done, _ = await svc.execute(view.proposal_id)
    assert done.status == "executed"
    assert sku_item(wired, "DT-MSK-001")["reorder_level"] == 10
    puts = [r for r in wired.fake.api_requests() if r.method == "PUT"]
    assert json.loads(puts[0].content) == {"reorder_level": 10.0}


# ---------------------------------------------------------------- the guards


async def test_wrong_sku_does_not_approve(wired: Wired) -> None:
    svc = changes(wired)
    item = sku_item(wired, "DT-SOC-001")
    view = await svc.propose_adjustment(item_id=item["item_id"], delta=1, reason="lost", note=None)
    with pytest.raises(Exception, match="does not match"):
        svc.approve(view.proposal_id, approver="human", typed_sku="DT-SOC-002")
    assert svc.get(view.proposal_id).status == "pending_approval"


async def test_proposals_expire(wired: Wired) -> None:
    clock = Clock()
    svc = changes(wired)
    svc._clock = clock
    item = sku_item(wired, "DT-SOC-001")
    view = await svc.propose_adjustment(item_id=item["item_id"], delta=1, reason="lost", note=None)
    clock.t += 16 * 60
    with pytest.raises(Exception, match="expired"):
        await svc.execute(view.proposal_id)
    assert svc.get(view.proposal_id).status == "expired"


async def test_precondition_drift_blocks_stale_write(wired: Wired) -> None:
    svc = changes(wired)
    item = sku_item(wired, "DT-SOC-001")
    view = await svc.propose_adjustment(item_id=item["item_id"], delta=-5, reason="lost", note=None)
    svc.approve(view.proposal_id, approver="human", typed_sku="DT-SOC-001")
    item["stock_on_hand"] = float(item["stock_on_hand"]) - 2  # someone sold 2 meanwhile
    with pytest.raises(Exception, match=r"not .* as when proposed") as exc:
        await svc.execute(view.proposal_id)
    assert getattr(exc.value, "agent_code", "") == "precondition_failed"
    assert adjustment_posts(wired) == []
    assert svc.get(view.proposal_id).status == "failed"


async def test_ambiguous_failure_reconciles_by_reference(wired: Wired) -> None:
    svc = changes(wired)
    item = sku_item(wired, "DT-SOC-001")
    view = await svc.propose_adjustment(item_id=item["item_id"], delta=2, reason="lost", note=None)
    svc.approve(view.proposal_id, approver="human", typed_sku="DT-SOC-001")
    # Zoho applied the write but the response was lost.
    wired.fake.adjustments.append(
        {"inventory_adjustment_id": "777", "reference_number": view.proposal_id}
    )
    wired.fake.fail_next(Failure(200, {"code": 0, "item": item}))  # the fresh re-read succeeds
    wired.fake.fail_next(Failure(502))  # POST answer lost
    done, _ = await svc.execute(view.proposal_id)
    assert done.status == "executed"
    assert done.zoho_reference == "777"
    assert len(adjustment_posts(wired)) == 1  # never retried


async def test_ambiguous_failure_without_evidence_is_flagged(wired: Wired) -> None:
    svc = changes(wired)
    item = sku_item(wired, "DT-SOC-001")
    view = await svc.propose_adjustment(item_id=item["item_id"], delta=2, reason="lost", note=None)
    svc.approve(view.proposal_id, approver="human", typed_sku="DT-SOC-001")
    wired.fake.fail_next(Failure(200, {"code": 0, "item": item}))
    wired.fake.fail_next(Failure(exception=httpx.ReadTimeout))
    with pytest.raises(Exception, match="could not be found") as exc:
        await svc.execute(view.proposal_id)
    assert getattr(exc.value, "agent_code", "") == "upstream_error"
    assert svc.get(view.proposal_id).status == "outcome_unknown"
    assert len(adjustment_posts(wired)) == 1


@pytest.mark.parametrize(
    ("delta", "message"),
    [(0, "non-zero"), (51, "at most 50"), (-500, "at most 50")],
)
async def test_adjustment_bounds(wired: Wired, delta: int, message: str) -> None:
    item = sku_item(wired, "DT-SOC-001")
    with pytest.raises(Exception, match=message):
        await changes(wired).propose_adjustment(
            item_id=item["item_id"], delta=delta, reason="lost", note=None
        )


async def test_stock_cannot_go_negative(wired: Wired) -> None:
    item = sku_item(wired, "DT-SAR-002")  # 1 on hand
    with pytest.raises(Exception, match="negative"):
        await changes(wired).propose_adjustment(
            item_id=item["item_id"], delta=-2, reason="lost", note=None
        )


async def test_daily_write_cap(wired: Wired) -> None:
    svc = changes(wired)
    svc.daily_write_cap = 1
    item = sku_item(wired, "DT-SOC-001")
    for n in range(2):
        view = await svc.propose_adjustment(
            item_id=item["item_id"], delta=1, reason="lost", note=None
        )
        svc.approve(view.proposal_id, approver="human", typed_sku="DT-SOC-001")
        if n == 0:
            await svc.execute(view.proposal_id)
        else:
            with pytest.raises(Exception, match="cap"):
                await svc.execute(view.proposal_id)


async def test_proposal_ids_are_validated_by_schema(wired: Wired) -> None:
    async with Client(build_server(wired.services, toolset="all")) as c:
        result = await c.call_tool("execute_approved_change", {"proposal_id": "'; DROP TABLE"})
    assert result.is_error


def test_cli_refuses_to_approve_without_a_terminal(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["changes", "approve", "CHG-00000000"]) == 1  # pytest's stdin is not a TTY
    assert "interactive terminal" in capsys.readouterr().err


async def test_ids_copied_with_typographic_dashes_still_work(wired: Wired) -> None:
    svc = changes(wired)
    item = sku_item(wired, "DT-SOC-001")
    view = await svc.propose_adjustment(item_id=item["item_id"], delta=1, reason="lost", note=None)
    pasted = " " + view.proposal_id.replace("-", "\u2011").lower() + " "  # as copied from a chat
    approved = svc.approve(pasted, approver="human", typed_sku="DT-SOC-001")
    assert approved.status == "approved"
    done, _ = await svc.execute(view.proposal_id.replace("-", "\u2013"))
    assert done.status == "executed"
    assert svc.get(pasted).status == "executed"
