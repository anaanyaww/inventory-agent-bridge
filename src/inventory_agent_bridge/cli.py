"""`iab` command-line entry point.

Subcommands are added phase by phase (auth, quota, serve, changes, agent).
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence

from inventory_agent_bridge import __version__


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="iab",
        description="inventory-agent-bridge: MCP connector for Zoho Inventory.",
    )
    parser.add_argument("--version", action="version", version=f"iab {__version__}")
    parser.add_subparsers(dest="command", metavar="<command>")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help(sys.stderr)
        return 2
    return 0  # pragma: no cover - replaced as subcommands land


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
