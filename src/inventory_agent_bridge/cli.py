"""`iab` command-line entry point.

Human-facing output goes to stdout for CLI commands; `iab serve` (later) never writes to stdout
except MCP protocol frames.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import webbrowser
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import cast

from inventory_agent_bridge import __version__
from inventory_agent_bridge.auth.errors import AuthError
from inventory_agent_bridge.auth.login import interactive_login
from inventory_agent_bridge.auth.oauth import SCOPES
from inventory_agent_bridge.auth.tokens import Profile
from inventory_agent_bridge.config import ConfigError, load_settings
from inventory_agent_bridge.domain.changes import ProposalView
from inventory_agent_bridge.observability import configure_logging
from inventory_agent_bridge.runtime import Runtime, open_runtime
from inventory_agent_bridge.zoho.errors import ZohoError
from inventory_agent_bridge.zoho.organizations import Organization, list_organizations


def _say(message: str = "") -> None:
    print(message)


def _notify(message: str) -> None:
    print(message, file=sys.stderr)


def _select_org(rt: Runtime, orgs: list[Organization]) -> Organization | None:
    configured = rt.settings.zoho_organization_id
    if configured:
        found = next((o for o in orgs if o.organization_id == configured), None)
        if found:
            rt.zoho.organization_id = found.organization_id
        return found
    chosen = orgs[0] if len(orgs) == 1 else next((o for o in orgs if o.is_default), None)
    if chosen is None:
        return None
    rt.store.set(rt.org_state_key, chosen.organization_id)
    rt.zoho.organization_id = chosen.organization_id
    return chosen


def _print_orgs(rt: Runtime, orgs: list[Organization]) -> None:
    selected = _select_org(rt, orgs)
    for org in orgs:
        marker = "*" if selected and org.organization_id == selected.organization_id else " "
        _say(
            f"  {marker} {org.name}  (organization_id={org.organization_id}, "
            f"{org.currency_code or '?'}, {org.time_zone or '?'})"
        )
    if selected is None:
        _say("  No organization selected: set ZOHO_ORGANIZATION_ID in .env to one of the above.")


async def _auth_login(profile: Profile, open_browser: bool) -> int:
    settings = load_settings()
    async with open_runtime(settings, profile=profile) as rt:
        await interactive_login(
            oauth=rt.oauth,
            store=rt.token_store,
            key=rt.token_key,
            profile=profile,
            client_id=settings.zoho_client_id,
            use_pkce=settings.zoho_use_pkce,
            open_browser=webbrowser.open if open_browser else (lambda _url: None),
            notify=_notify,
        )
        _say(f"Logged in (profile={profile}, dc={rt.dc.code}). Token stored in the OS keychain.")
        orgs = await list_organizations(rt.zoho)
        _say("Organizations:")
        _print_orgs(rt, orgs)
    return 0


async def _auth_status(profile: Profile) -> int:
    settings = load_settings()
    async with open_runtime(settings, profile=profile) as rt:
        stored = rt.tokens.peek()
        if stored is None:
            _say(f"Not logged in (profile={profile}). Run: uv run iab auth login")
            return 1
        tokens = await rt.tokens.current()
        minutes = int((tokens.expires_at - datetime.now(UTC)).total_seconds() // 60)
        _say(f"Profile:        {profile}")
        _say(f"Data center:    {rt.dc.code}  (api_domain={tokens.api_domain})")
        _say(f"Logged in at:   {stored.obtained_at:%Y-%m-%d %H:%M} UTC (last token mint)")
        _say(f"Access token:   valid for ~{minutes} min (auto-refreshes)")
        _say(f"Refreshes now:  {rt.tokens.refresh_count}")
        _say(f"Scopes:         {', '.join(tokens.scopes)}")
        orgs = await list_organizations(rt.zoho)
        _say("Organizations:")
        _print_orgs(rt, orgs)
    return 0


async def _quota() -> int:
    settings = load_settings()
    async with open_runtime(settings) as rt:
        snap = rt.governor.snapshot()
        _say(f"Last minute:   {snap.minute_used}/{snap.minute_limit} calls (Zoho cap 100/min)")
        _say(f"Last 24 hours: {snap.day_used}/{snap.day_budget} calls (Zoho Free cap 1000/day)")
        _say(f"Remaining:     {snap.day_remaining} today, {snap.minute_remaining} this minute")
        if snap.cooldown_reason:
            _say(f"Cooldown:      {snap.cooldown_reason}, {snap.cooldown_remaining_s:.0f}s left")
        _say(f"Ledger:        {rt.store.path}")
    return 0


async def _serve(toolset: str) -> int:
    from inventory_agent_bridge.surface.server import Services, build_server

    settings = load_settings()
    configure_logging(settings.iab_log_level)
    async with open_runtime(settings) as rt:
        if not rt.zoho.organization_id:
            raise ConfigError("No Zoho organization selected; run `uv run iab auth status` first.")
        services = Services.build(
            client=rt.zoho,
            governor=rt.governor,
            tokens=rt.tokens,
            data_center=rt.dc.code,
            store=rt.store,
        )
        server = build_server(services, toolset="all" if toolset == "all" else "read")
        await server.run_stdio_async()
    return 0


def server_env() -> dict[str, str]:
    """Environment for the MCP server subprocess: no LLM API keys, only what it needs."""
    import os

    keep = ("PATH", "HOME", "USER", "LOGNAME", "LANG", "TMPDIR", "SSL_CERT_FILE")
    return {
        k: v for k, v in os.environ.items() if k in keep or k.startswith(("ZOHO_", "IAB_", "UV_"))
    }


async def _agent_ask(question: str, chain_spec: str | None, toolset: str) -> int:
    from datetime import datetime
    from pathlib import Path
    from zoneinfo import ZoneInfo

    from mcp import Client, StdioServerParameters

    from inventory_agent_bridge.agent.chain import ModelChain
    from inventory_agent_bridge.agent.loop import run_agent
    from inventory_agent_bridge.agent.providers import ChatClient, ModelRef
    from inventory_agent_bridge.runtime import new_http_client

    settings = load_settings()
    refs = [ModelRef.parse(x) for x in (chain_spec or settings.iab_model_chain).split(",") if x]
    params = StdioServerParameters(
        command="uv",
        args=["run", "--quiet", "iab", "serve", "--toolset", toolset],
        cwd=Path.cwd(),
        env=server_env(),
    )
    async with new_http_client() as http, Client(params) as mcp:
        chain = ModelChain(ChatClient(settings, http), refs)
        result = await run_agent(
            question,
            mcp=mcp,
            chain=chain,
            today=datetime.now(ZoneInfo("Asia/Kolkata")).date(),
        )
    _say(result.answer or "(no answer)")
    tools = ", ".join(t.name for t in result.tool_calls) or "none"
    _notify(
        f"\n[model {', '.join(result.models_used) or '-'} | tools: {tools} | "
        f"zoho calls {result.zoho_calls} | llm calls {result.llm_calls} | "
        f"tokens {result.prompt_tokens}+{result.completion_tokens} | {result.latency_s:.1f}s]"
    )
    if result.error:
        _notify(f"error: {result.error}")
        return 1
    return 0


def _print_proposal(view: ProposalView) -> None:
    p = view.preview
    _say(f"{view.proposal_id}  [{view.status}]  {view.kind}")
    _say(f"  item:    {view.sku}  {view.name}  (item_id {view.item_id})")
    _say(f"  change:  {p.field_name} {p.before:g} -> {p.after:g}  ({p.delta:+g})")
    if p.reason:
        _say(f"  reason:  {p.reason}" + (f"  note: {p.note}" if p.note else ""))
    _say(f"  expires: {view.expires_at}")
    if view.approved_by:
        _say(f"  approved by {view.approved_by} at {view.approved_at}")
    if view.executed_at:
        _say(
            f"  finished {view.executed_at}  zoho ref {view.zoho_reference or '-'}"
            + (f"  ({view.detail})" if view.detail else "")
        )


async def _changes(action: str, proposal_id: str | None, include_closed: bool) -> int:
    import getpass

    from inventory_agent_bridge.domain.cache import TTLCache
    from inventory_agent_bridge.domain.changes import ChangeService
    from inventory_agent_bridge.domain.inventory import InventoryService

    if action in ("approve", "reject") and not (sys.stdin.isatty() and sys.stdout.isatty()):
        _notify(
            "error: approving or rejecting needs a person at an interactive terminal; "
            "it cannot be scripted or run by an agent."
        )
        return 1
    settings = load_settings()
    async with open_runtime(settings) as rt:
        svc = ChangeService(rt.zoho, InventoryService(rt.zoho, TTLCache()), rt.store)
        if action == "list":
            views = svc.list_proposals(include_closed=include_closed)
            if not views:
                _say("No open proposals." if not include_closed else "No proposals.")
            for view in views:
                _print_proposal(view)
            return 0
        if not proposal_id:
            raise ConfigError("A proposal id is required.")
        if action == "show":
            _print_proposal(svc.get(proposal_id))
            for ts, event, actor in svc.audit(proposal_id):
                _say(f"    {ts}  {event:<16} by {actor}")
            return 0
        view = svc.get(proposal_id)
        _print_proposal(view)
        approver = getpass.getuser()
        if action == "reject":
            svc.reject(proposal_id, approver=approver)
            _say("Rejected.")
            return 0
        typed = await asyncio.to_thread(
            input, f"\nType the SKU ({view.sku}) to approve this change, anything else to cancel: "
        )
        svc.approve(proposal_id, approver=approver, typed_sku=typed)
        _say(f"Approved by {approver}. The agent can now execute it (valid for 15 minutes).")
    return 0


async def _auth_logout(profile: Profile) -> int:
    settings = load_settings()
    async with open_runtime(settings, profile=profile) as rt:
        stored = rt.tokens.peek()
        if stored is None:
            _say("Nothing to do: not logged in.")
            return 0
        try:
            await rt.oauth.revoke(stored.refresh_token)
            _say("Refresh token revoked at Zoho.")
        except AuthError as exc:
            _say(f"Warning: revoke failed ({exc}); removing the local copy anyway.")
        rt.token_store.delete(rt.token_key)
        _say("Local tokens deleted from the keychain.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="iab",
        description="inventory-agent-bridge: MCP connector for Zoho Inventory.",
    )
    parser.add_argument("--version", action="version", version=f"iab {__version__}")
    commands = parser.add_subparsers(dest="command", metavar="<command>")

    commands.add_parser("quota", help="show Zoho API usage from the local ledger (no API call)")
    serve = commands.add_parser("serve", help="run the MCP server over stdio")
    serve.add_argument(
        "--toolset",
        choices=["read", "all"],
        default="read",
        help="'read' (default) exposes read-only tools; 'all' adds the guarded write tools",
    )
    changes = commands.add_parser("changes", help="review and approve proposed stock changes")
    change_cmds = changes.add_subparsers(dest="changes_command", metavar="<action>", required=True)
    listing = change_cmds.add_parser("list", help="open proposals (no API call)")
    listing.add_argument("--all", action="store_true", help="include closed proposals")
    for name, text in (
        ("show", "details and audit trail"),
        ("approve", "approve a proposal (interactive terminal only)"),
        ("reject", "reject a proposal (interactive terminal only)"),
    ):
        change_cmds.add_parser(name, help=text).add_argument("proposal_id")
    agent = commands.add_parser("agent", help="demo agent (free LLMs) using the MCP server")
    agent_cmds = agent.add_subparsers(dest="agent_command", metavar="<action>", required=True)
    ask = agent_cmds.add_parser("ask", help="ask one question against live Zoho")
    ask.add_argument("question")
    ask.add_argument("--chain", help="comma-separated provider:model list (overrides .env)")
    ask.add_argument("--toolset", choices=["read", "all"], default="read")
    auth = commands.add_parser("auth", help="log in to Zoho and manage tokens")
    auth_cmds = auth.add_subparsers(dest="auth_command", metavar="<action>", required=True)
    for name, help_text in (
        ("login", "browser login (OAuth authorization code + PKCE)"),
        ("status", "show token and organization status (1 API call)"),
        ("logout", "revoke the refresh token and delete local tokens"),
        ("scopes", "print the OAuth scopes a profile requests"),
    ):
        sub = auth_cmds.add_parser(name, help=help_text)
        sub.add_argument("--profile", choices=["runtime", "seed"], default="runtime")
        if name == "login":
            sub.add_argument(
                "--no-browser", action="store_true", help="print the URL instead of opening it"
            )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help(sys.stderr)
        return 2

    configure_logging()
    profile = cast(Profile, getattr(args, "profile", "runtime"))
    try:
        if args.command == "changes":
            return asyncio.run(
                _changes(
                    args.changes_command,
                    getattr(args, "proposal_id", None),
                    getattr(args, "all", False),
                )
            )
        if args.command == "agent":
            return asyncio.run(_agent_ask(args.question, args.chain, args.toolset))
        if args.command == "serve":
            return asyncio.run(_serve(args.toolset))
        if args.command == "quota":
            return asyncio.run(_quota())
        if args.command == "auth":
            if args.auth_command == "scopes":
                _say(",".join(SCOPES[profile]))
                return 0
            if args.auth_command == "login":
                return asyncio.run(_auth_login(profile, open_browser=not args.no_browser))
            if args.auth_command == "status":
                return asyncio.run(_auth_status(profile))
            if args.auth_command == "logout":
                return asyncio.run(_auth_logout(profile))
    except (ConfigError, AuthError, ZohoError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 2  # pragma: no cover - argparse rejects unknown commands first


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
