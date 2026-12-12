# What an agent can and cannot do with this connector

The connector exposes one merchant's Zoho Inventory to an AI agent over MCP. It is built for
inventory questions ("what's low?", "what's on this order?") and for a small set of stock
corrections that a person approves.

## Autonomy levels

| Level | What | How it is enforced |
|---|---|---|
| **Agent acts alone** | Read items, stock, sales orders; low-stock report; connection and quota status | Read tools only (`--toolset read`, the default) |
| **Agent recommends, human acts elsewhere** | Reorder quantities, purchase orders, chasing customers, voiding or editing orders, price changes | No tool exists; the agent can only say it in text |
| **Agent proposes, human approves** | Stock adjustments (damage, stocktake, loss, returns), reorder-level changes | `--toolset all`; approval is a separate CLI step needing an interactive terminal and the typed SKU |
| **Never** | Deleting anything, changing sales orders, customer contact data, bulk updates | Not implemented; the OAuth token lacks the scopes; client allowlist rejects other writes |

## Tools

All tools return structured JSON with a `meta` block: Zoho calls spent, cache hit, remaining quota.
Errors come back as `{"error": {"code", "message", "hint", "retry_after_s"}}`.

| Tool | Kind | Typical Zoho calls | Notes |
|---|---|---|---|
| `get_connection_status` | read (local) | 0 | org, data center, token lifetime, quota, session budget |
| `list_items` | read | 1 | paginated; `page.has_more` / `next_page` |
| `search_items` | read | 1 | name/SKU text, or exact SKU |
| `get_item` | read | 1-2 | on hand, committed, available for sale, prices, description (`untrusted_text`) |
| `get_low_stock_report` | read | 1 per 200 items | uses available-for-sale, which Zoho's own filter ignores |
| `list_sales_orders` | read | 1 | status and date filters, newest first |
| `search_sales_orders` | read | 1-3 | by number, reference, customer name, or item (SKU or name) |
| `get_sales_order` | read | 1-2 | line items, shipped/invoiced quantities, notes (`untrusted_text`) |
| `propose_stock_adjustment` | write-guarded | 1-2 | records a proposal locally; changes nothing in Zoho |
| `propose_reorder_level_change` | write-guarded | 1-2 | same |
| `execute_approved_change` | write | 2 | only after human approval; refuses stale, expired or repeated execution |
| `get_change_status` | read (local) | 0 | proposal lifecycle |

The machine-readable spec, generated from code, is [`tools.json`](tools.json).

## What the agent will not see

- Customer email, phone, billing or shipping address: never copied out of Zoho responses.
- Customer full names: shortened to "First L." (enough to tell orders apart).
- Salesperson and org-owner identities.
- Hidden characters (zero-width, bidi overrides, escape sequences): stripped from every string.

## Limits an agent should expect

| Limit | Value | Agent-visible behavior |
|---|---|---|
| Zoho calls per minute | 60 (Zoho allows 100) | `rate_limited` with `retry_after_s`; never a hang |
| Zoho calls per rolling 24 h | 800 (Zoho Free allows 1000) | `daily_quota_exhausted` |
| Tool calls per session | 40 | `session_budget_exceeded` |
| Zoho calls per session | 60 | `session_budget_exceeded` |
| Wall-clock per tool call | 45 s (20 s per Zoho call) | `upstream_error` |
| Write changes per 24 h | 10 | execution refused |
| Stock adjustment size | 50 units | proposal refused |
| Data freshness | items 60 s, orders 120 s cache | `meta.cache_hit` tells the agent |

## Known gaps

See [LIMITATIONS.md](LIMITATIONS.md). The main ones: single organization, single location,
read-heavy queries over very large catalogs are not optimized, and approvals need a terminal.
