"""Generate docs/tools.json (the MCP tool spec) from the code, or check it is up to date.

Usage:
    uv run python scripts/export_tools.py          # regenerate
    uv run python scripts/export_tools.py --check  # CI: fail if the file is stale
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

from inventory_agent_bridge.surface.server import INSTRUCTIONS, Services, Toolset, build_server

OUT = Path(__file__).resolve().parent.parent / "docs" / "tools.json"


async def tool_specs(toolset: Toolset) -> list[dict[str, Any]]:
    # Building the server touches no services; listing tools makes no calls.
    stub = cast(
        Services,
        SimpleNamespace(governor=None, inventory=None, orders=None, changes=object()),
    )
    server = build_server(stub, toolset=toolset)
    tools = await server.list_tools()
    return [t.model_dump(mode="json", by_alias=True, exclude_none=True) for t in tools]


async def render() -> str:
    spec = {
        "server": "inventory-agent-bridge",
        "transport": ["stdio"],
        "instructions": INSTRUCTIONS,
        "toolsets": {
            "read": await tool_specs("read"),
            "all": await tool_specs("all"),
        },
    }
    return json.dumps(spec, indent=2, ensure_ascii=False) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    text = asyncio.run(render())
    if args.check:
        if not OUT.exists() or OUT.read_text() != text:
            print("docs/tools.json is stale: run `uv run python scripts/export_tools.py`")
            return 1
        print("docs/tools.json is up to date")
        return 0
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(text)
    print(f"wrote {OUT.relative_to(OUT.parent.parent)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
