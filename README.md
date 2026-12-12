# inventory-agent-bridge

An MCP connector that lets AI agents read Zoho Inventory (items, stock, sales orders) and
propose stock changes that a human approves before they run.

> Work in progress. The full README (quickstart, architecture, eval results) lands with v1.0.0.

## Development

```bash
uv sync
uv run ruff format --check . && uv run ruff check . && uv run mypy && uv run pytest -q
```
