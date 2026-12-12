"""inventory-agent-bridge: an MCP connector for Zoho Inventory."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("inventory-agent-bridge")
except PackageNotFoundError:  # pragma: no cover - only when running from a raw checkout
    __version__ = "0.0.0"

__all__ = ["__version__"]
